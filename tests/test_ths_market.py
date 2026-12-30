"""Constructed reference and index responses. No credentials or network calls."""

from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from unittest import TestCase

from tianshu.facts import _canonical
from tianshu.ths_market import parse, reconcile, request
from tests.test_workbench import fixture


DAY = "2026-12-29"
AT = datetime.fromisoformat(DAY + "T15:08:00+08:00")
PREVIOUS = "2026-12-28"
CODE = "886042.TI"


def ms(day=DAY, clock="00:00:00"):
    return int(datetime.fromisoformat(day+"T"+clock+"+08:00").timestamp())*1000


def snapshot():
    data, _, _ = fixture(day=DAY)
    del data["observations"]
    data["market"]["context"] = dict(payload=dict(indexes=[
        dict(name=CODE, close=1010, prior=1000, amount_cny=1_234_567_890)]))
    return data


class ReferenceTests(TestCase):
    def test_scoped_tickers_and_current_constituents_cannot_rewrite_a_day(self):
        data = snapshot()
        original = deepcopy(data)
        q = dict(q="990099.SZ", exchange="SZ")
        self.assertEqual(request("tickers-search", q)["asset_type"], "a-share")
        self.assertEqual(request("tickers-list", {}), dict(offset=0, limit=1000, asset_type="a-share"))
        stock = dict(thscode=q["q"], ticker="990099", name=data["evidence"][0]["name"])
        row = dict(**stock, currency="CNY", asset_type="a-share", exchange="SZ", list_date="2020-01-01")
        for kind, params, item in (("tickers-list", {}, row), ("tickers-search", q, row),
                                   ("ths-stock-list", dict(thscode=CODE), stock)):
            packet = dict(timestamp=ms(), item=[item])
            result = parse(kind, params, packet, AT)
            self.assertTrue(result["current_only"])
            self.assertEqual(result["items"][0]["entity_id"], "SZ:stock:990099")
            reconcile(kind, result, data)
            data["evidence"][0]["name"] = "另一名称"
            with self.assertRaises(ValueError):
                reconcile(kind, result, data)
            data["market"]["trade_date"] = PREVIOUS
            reconcile(kind, result, data)
            data = deepcopy(original)
            with self.assertRaises(ValueError):
                parse(kind, params, packet | {"item": [item, item]}, AT)
        self.assertEqual(data, original)
        tag = request("ths-index-list", {"tag": "INDUSTRY"})
        result = parse("ths-index-list", tag, dict(timestamp=ms(), item=[dict(name="测试行业", thscode=CODE)]), AT)
        self.assertEqual(result["items"][0]["asset_type"], "a-share-index")
        self.assertNotIn("entity_id", result["items"][0])
        for field, value in (("asset_type", "fund-etf"), ("currency", "USD"), ("exchange", "SH"),
                             ("ticker", "990098"), ("last_trade_date", "2019-12-31")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                parse("tickers-search", q, dict(timestamp=ms(), item=[row | {field: value}]), AT)

    def test_shanghai_calendar_not_a_historical_roster(self):
        days = [dict(date=d.replace("-", ""), date_ms=ms(d)) for d in (PREVIOUS, DAY)]
        packet = dict(timestamp=ms(), item=days)
        result = parse("trading-days", {}, packet, AT)
        self.assertEqual(result["items"], [PREVIOUS, DAY])
        reconcile("trading-days", result, snapshot())
        with self.assertRaises(ValueError):
            reconcile("trading-days", parse("trading-days", {}, packet | dict(item=days[:1]), AT), snapshot())
        for rows in (days[::-1], days*2, [days[0] | dict(date_ms=ms())],
                     [days[1] | dict(date_ms=ms()+1)], [days[1] | dict(date_ms=ms()//1000)],
                     [dict(date="20251226", date_ms=ms("2025-12-26"))]):
            with self.assertRaises(ValueError):
                parse("trading-days", {}, packet | dict(item=rows), AT)

    def test_limit_and_asset_guards_before_any_call(self):
        history = dict(interval="1d", start=ms("2021-12-29"), end=ms(), thscode=CODE)
        self.assertEqual(request("index-historical", history, now=AT), history)
        for kind, query in (
            ("tickers-list", dict(asset_type="a-share,forex")), ("tickers-list", dict(limit=10001)),
            ("tickers-list", dict(offset=True)), ("tickers-search", dict(q="股票", limit=51)),
            ("trading-days", dict(year=2020)), ("ths-stock-list", dict(thscode=CODE+","+CODE)),
            ("ths-index-list", dict(tag="bond")), ("index-snapshot", {}),
            ("index-historical", history | dict(start=history["start"]-1)),
            ("index-historical", history | dict(interval="1m")), ("index-historical", history | dict(adjust="none")),
            ("index-historical-batch", dict(start=ms(), end=ms(), interval="1d", thscodes=",".join([CODE]*11))),
        ):
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                request(kind, query, now=AT)

    def test_index_point_units_batch_time_and_daily_context(self):
        q = dict(thscodes=CODE)
        item = dict(thscode=CODE, ticker=CODE[:6], open_price=1002, low_price=990, high_price=1020,
                    last_price=1010, prev_price=1000, price_change=10, price_change_ratio_pct=Decimal("1.00"),
                    turnover=1_234_567_890, volume=20_000_000)
        payload = dict(timestamp=ms(clock="15:00:00"), item=[item], total=1)
        result = parse("index-snapshot", q, payload, AT)
        with self.assertRaises(ValueError):
            parse("index-snapshot", q, dict(payload, total=8), AT)
        self.assertIn('"change_pct":1.00', _canonical(result))
        self.assertEqual(result["items"][0]["volume_shares"], 20_000_000)
        data = snapshot()
        reconcile("index-snapshot", result, data)
        data["market"]["context"]["payload"]["indexes"][0]["close"] = 1009
        with self.assertRaises(ValueError):
            reconcile("index-snapshot", result, data)
        batch = parse("index-snapshot", dict(thscodes=CODE+",000300.SH"), payload, AT)
        self.assertIsNone(batch["items"][0]["source_time"])
        self.assertEqual(batch["missing"], ["000300.SH"])
        reconcile("index-snapshot", batch, data)
        for patch in (dict(price_change_ratio_pct=Decimal(".01")), dict(price_change=9), dict(volume=-1),
                      dict(low_price=1011), dict(turnover=-1), dict(ticker="123456")):
            with self.assertRaises(ValueError):
                parse("index-snapshot", q, payload | dict(item=[item | patch]), AT)

    def test_index_daily_groups_may_be_empty_or_missing(self):
        q = dict(interval="1d", start=ms(PREVIOUS), end=ms())
        bar = dict(date_ms=ms(), open_price=999, low_price=987, high_price=1020, close_price=1010,
                   volume=20_000_000, turnover=1_234_567_890)
        series = dict(timestamp=ms(clock="15:00:00"), item=[bar | dict(date_ms=ms(PREVIOUS)), bar])
        values = parse("index-historical", q | dict(thscode=CODE), series | dict(adjust=None), AT)
        self.assertIsNone(values["items"][0]["source_time"])
        self.assertEqual(values["items"][1]["source_time"], DAY+"T15:00:00+08:00")
        reconcile("index-historical", values, snapshot())
        kind = "index-historical-batch"
        params = q | dict(thscodes=CODE+",399001.SZ,000300.SH")
        first = series | dict(thscode=CODE)
        second = dict(thscode="399001.SZ", timestamp=None, item=[])
        data = dict(interval="1d", adjust=None, item=[first, second])
        result = parse(kind, params, data, AT)
        self.assertEqual(result["items"], values["items"])
        self.assertEqual((result["empty"], result["missing"]), (["399001.SZ"], ["000300.SH"]))
        self.assertIsNone(parse(kind, params, data | dict(item=[first | dict(timestamp=ms())]), AT)
                          ["items"][-1]["source_time"])
        for group in ([second, first], [first, first], [first | dict(timestamp=ms("2026-12-30"))],
                      [first | dict(item=[bar, bar])], [second | dict(timestamp=ms())]):
            with self.assertRaises(ValueError):
                parse(kind, params, data | dict(item=group), AT)
