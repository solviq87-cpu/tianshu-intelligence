"""Synthetic Financial-API receipts. No service, credentials, archives or notifications."""

from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
from unittest import TestCase

from tests.test_pool_input import published
from tianshu.facts import _canonical
from tianshu.ths_signals import ENDPOINTS, parse, reconcile, request


DAY = "2026-12-29"
MIDNIGHT = datetime.fromisoformat(DAY+"T00:00:00+08:00")
MS = int(MIDNIGHT.timestamp())*1000
AT = MIDNIGHT + timedelta(hours=16)
READY = MS + 15*3600_000
STOCK = dict(thscode="600001.SH", ticker="600001", name="合成领涨股")
UP = dict(STOCK, is_st=False, is_new=False, last_price=11, price_change_ratio_pct=10,
          limit_up_time="09:35", continue_day_cnt=2, seal_money=500_000, max_seal_money=700_000)
POOL = dict(date_ms=MS)


def page(*items, size=50):
    p = dict(size=size, page=1, total=len(items))
    p.update(pages=1) if size == 50 else p.update(has_next=False)
    return dict(timestamp=READY, item=list(items), pagination=p)


def read(kind, q, data, received=AT):
    params = request(kind, q)
    result = parse(kind, params, data, received)
    _canonical(result)
    return result


class SignalEvidence(TestCase):
    def test_queries_no_implicit_date_unbounded_codes_or_custom_url(self):
        self.assertEqual(len(ENDPOINTS), 10)
        self.assertTrue(all(v == "/api/a-share/" + ("auction/" if k == "short-term-benchmark"
                            else "special-data/") + k for k, v in ENDPOINTS.items()))
        for kind, params in (("limit-up-pool", {}), ("limit-break-pool", dict(POOL, size=201)),
                             ("limit-down-pool", dict(POOL, sort_field="seal_money")),
                             ("limit-up-pool", dict(date_ms=MS+1)), ("limit-up-pool", dict(POOL, page=True)),
                             ("limit-up-ladder", {"date": DAY}), ("limit-up-statistics", {"date": "2026-12-32"}),
                             ("abnormal-monitor-list", {"size": 31}), ("anomaly-analysis-list", {"tag_codes": "HOT"}),
                             ("anomaly-analysis-stock", {"thscodes": ",".join(["600001.SH"]*51)}),
                             ("auction-stock-opportunities", {"date": DAY, "warn_types": "68728"}),
                             ("short-term-benchmark", {"date": DAY, "url": "ignored"})):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                request(kind, params)
        self.assertEqual(request("anomaly-analysis-list", {"tag_codes": "limit_up,LIMIT_UP"}),
                         {"tag_codes": "LIMIT_UP"})

    def test_pool_units_pagination_times_and_closing_cross_check(self):
        kind = "limit-up-pool"
        data = page(UP)
        result = read(kind, POOL, data)
        item, = result["items"]
        self.assertIsNone(item["source_time"])
        self.assertNotIn("seal_shares", item)
        self.assertEqual((item["trade_date"], item["limit_up_minute"], item["seal_amount_cny"], item["streak"]),
                         (DAY, "09:35", 500_000, 2))
        snapshot, _, _ = published()
        del snapshot["observations"]
        ev = snapshot["evidence"][1]
        ev.update(entity_id=item["entity_id"], pattern_inputs=dict(payload=dict(values=dict(
            streak=2, seal_amount_cny=500_000))))
        original = deepcopy(snapshot)
        self.assertEqual(reconcile(kind, result, snapshot), result)
        self.assertEqual(snapshot, original)
        for patch in (dict(continue_day_cnt=3), dict(seal_money=500_001), dict(last_price=12), dict(is_st=True)):
            with self.assertRaises(ValueError):
                reconcile(kind, read(kind, POOL, page(UP | patch)), snapshot)
        for patch in (dict(limit_up_time="16:00"), dict(limit_up_time="09:46:02"),
                      dict(max_seal_money=1), dict(ticker="000111"), dict(is_new=0)):
            with self.assertRaises(ValueError):
                read(kind, POOL, page(UP | patch))
        for bad in (page(UP, UP), dict(data, timestamp=MS//1000), dict(data, timestamp=MS+86400_000),
                    dict(data, pagination=dict(data["pagination"], total=2))):
            with self.assertRaises(ValueError):
                read(kind, POOL, bad)
        part = page(UP)
        part["pagination"].update(page=2, pages=2, total=51)
        self.assertFalse(read(kind, dict(POOL, page=2), part)["pagination"]["single_page"])

    def test_loss_and_reopened_do_not_invent_event_instants(self):
        down = dict(STOCK, last_price=9, price_change_ratio_pct=-10, turnover_ratio_pct=4,
                    first_limit_time="10:00", last_limit_time="13:01")
        item, = read("limit-down-pool", POOL, page(down))["items"]
        self.assertEqual((item["change_pct"], item["turnover_pct"], item["source_time"]), (-10, 4, None))
        with self.assertRaises(ValueError):
            read("limit-down-pool", POOL, page(dict(down, last_limit_time="09:30")))
        opened = dict(STOCK, last_price=10, price_change_ratio_pct=0, turnover_ratio_pct=5,
                      turnover=8_000_000, open_times=2)
        item, = read("limit-break-pool", POOL, page(opened))["items"]
        self.assertEqual((item["breaks"], item["turnover_raw"]), (2, 8_000_000))
        self.assertNotIn("amount_cny", item)
        with self.assertRaises(ValueError):
            read("limit-break-pool", POOL, page(dict(opened, open_times=0)))

    def test_ladder_cap_and_no_future_label(self):
        keys = "two_board three_board four_board five_board six_board seven_over".split()
        groups = {k: [] for k in keys}
        older = dict(STOCK, board_num=2, seal_nextday=True)
        groups["two_board"] = [older]
        data = dict(timestamp=READY, window=dict(length=2, date_list=["20261229", "20261228"],
                    board_caps=dict.fromkeys(keys, 4)), item=[
                        dict(date="20261229", boards={k: [] for k in keys}), dict(date="20261228", boards=groups)])
        result = read("limit-up-ladder", {}, data)
        self.assertTrue(result["capped"])
        self.assertEqual(result["items"][0]["trade_date"], "2026-12-28")
        self.assertNotIn("seal_nextday", _canonical(result))
        older["board_num"] = 3
        with self.assertRaises(ValueError):
            read("limit-up-ladder", {}, data)

    def test_promotion_ratio_and_exact_board_counts_are_distinct(self):
        data = dict(timestamp=READY, trade_date=DAY, open_stock_count=2, limit_up_stock_count=2,
                    touched_limit_up_stock_count=4, seal_rate=Decimal("0.50"),
                    page_boards=[dict(board_level="one", stock_count=1, promotion_rate=None),
                                 dict(board_level="five_plus", stock_count=1, promotion_rate=Decimal("0.25"))],
                    exact_boards=[dict(board_num=8, stock_count=1)])
        kind, params = "limit-up-statistics", dict(date=DAY)
        result = read(kind, params, data)
        self.assertEqual(result["seal_ratio"], Decimal("0.50"))
        self.assertEqual(result["exact_boards"], {"8": 1})
        self.assertIsNone(result["page_boards"]["one"]["promotion_ratio"])
        for patch in (dict(seal_rate=50), dict(trade_date="2026-12-28"), dict(open_stock_count=3)):
            with self.assertRaises(ValueError):
                read(kind, params, data | patch)

    def test_monitor_unidentified_retained_and_explanations_not_events(self):
        item = dict(thscode=None, name="", monitor_type=2, monitor_label="严重异动", start_date_ms=MS,
                    end_date_ms=MS+86400_000)
        p = page(item, dict(item, thscode=STOCK["thscode"], name=STOCK["name"], end_date_ms=None), size=30)
        del p["timestamp"]
        p["pagination"]["total"] = None
        result = read("abnormal-monitor-list", {}, p)
        self.assertIsNone(result["items"][0]["entity_id"])
        self.assertIsNone(result["items"][1]["end_date"])
        self.assertEqual(result["items"][1]["risk_label"], "严重异动")
        data = dict(timestamp=READY, item=[dict(thscode="600001.SH", stock_name="合成", tag_name="大涨")])
        result = read("anomaly-analysis-stock", dict(thscodes="600001.sh"), data)
        self.assertIsNone(result["items"][0]["source_time"])
        self.assertEqual(result, read("anomaly-analysis-list", {}, data) | {"kind": result["kind"]})
        with self.assertRaises(ValueError):
            read("anomaly-analysis-stock", dict(thscodes="600002.SH"), data)
        with self.assertRaises(ValueError):
            read("anomaly-analysis-list", {}, data, AT+timedelta(days=1))

    def test_warning_clock_not_match_and_volumes_never_guessed(self):
        base = dict(timestamp=READY, date=DAY, date_ms=MS, item=[dict(STOCK, auction_pct=2, tags=["高开"])])
        bench = read("short-term-benchmark", dict(date=DAY), base)
        self.assertEqual(bench["items"][0]["auction_pct"], 2)
        self.assertIsNone(bench["items"][0]["source_time"])
        self.assertIn("assembled_at", bench)
        first = dict(STOCK, warn_type="68710", warn_timestamp=MS+33600_000, bid_price=10, bid_amount=100000,
                     previous_amount=None, bid_volume=5000, previous_volume=None, bid_change_ratio=Decimal(".02"))
        kind, params = "auction-stock-opportunities", dict(date=DAY, thscodes="600001.SH")
        data = dict(page(first, dict(first, warn_type="68711"), size=20), mode="history", trade_date=DAY)
        one, two = read(kind, params, data)["items"]
        self.assertEqual((one["bid_change_ratio"], one["bid_volume_raw"], one["previous_volume_raw"]),
                         (Decimal(".02"), 5000, None))
        self.assertEqual(two["event_time"], DAY+"T09:20:00+08:00")
        self.assertNotIn("volume_shares", one)
        self.assertIsNone(one["source_time"])
        for at in (MS-1, READY+1, MS//1000):
            first["warn_timestamp"] = at
            with self.assertRaises(ValueError):
                read(kind, params, data)
