"""Fictional instruments and a disposable loopback delivery, never live stock data."""
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from contracts.observation import parse_timestamp
from tests.test_baostock import BASE, table
from tests.test_collection import endpoint, feeds, inputs
from tests.test_session import packet, ts
from tests.test_workbench import exchange_fixture
from tianshu.archive import backup, list_runs
from tianshu.collection import Reader, validate
from tianshu.chart_reader import read_chart
from tianshu.operations import verify_archive
from tianshu.review import public_reviews
from tianshu.scheduler import run
from tianshu.web import public_runs
from tools.verify_daily import SSE_COLUMNS, verify_daily

DAY = "2026-07-07"


class CloseWireTests(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory()))/"work.sqlite"
        self.replies, self.calls = {}, []
        self.url = self.enterContext(feeds(self.replies, self.calls))

    def profile(self, source="SSE"):
        data, ref, rights = exchange_fixture(source)
        data["mode"] = "daily"
        self.at = parse_timestamp(ref["as_of"])
        packet, = data.pop("observations")
        self.entity = packet["entity_id"]
        self.plan, _, _ = inputs(self.url)
        self.plan.update(sources=rights["sources"], valid_from=DAY+"T12:00:00+08:00",
                         valid_until=DAY+"T18:00:00+08:00", daily_at="15:30:00")
        self.routes = self.plan["routes"]
        self.routes.update(daily=endpoint(self.url+"daily", source, source) |
                           dict(format=source.lower()+"-close", batch_size=10),
                           daily_inputs=endpoint(self.url+"daily_inputs", "unit-local", "unit-local"))
        self.snapshot = data
        self.replies.update(daily=packet["raw_close"], daily_inputs=dict(snapshot=data),
                            context={k: rights[k] for k in ("calendar", "master")},
                            reference={k: v for k, v in ref.items() if k not in ("source", "quote_origin", "batch_id")})

    def cycle(self):
        return run(self.db, self.plan, once=True, clock=lambda: self.at)["close"]

    def test_exchange_to_selection_review_and_restore(self):
        for source, state in (("SSE", "eligible"), ("SZSE", "observe")):
            self.profile(source)
            self.db = self.db.with_name(source+".sqlite")
            self.calls.clear()
            self.assertEqual(self.cycle()["state"], "new")
            self.assertEqual(self.cycle()["state"], "complete")
            self.assertEqual([k for k, _ in self.calls], ["context", "daily", "daily_inputs", "reference"])
            self.assertEqual(self.calls[1][1]["entity_id"], [self.entity])
            if source == "SSE":
                self.assertEqual(self.calls[1][1]["select"], [SSE_COLUMNS])
            report, = public_runs(self.db, self.at, False)
            review, = public_reviews(self.db, self.at, False)
            item, = report["rows"]
            self.assertEqual(item["signal_id"], review["rows"][0]["signal_id"])
            self.assertEqual((item["status"], item["price"], item["pct"], item["prior"]),
                             (state, "11" if source == "SSE" else "11.00", "+10.00",
                              "10" if source == "SSE" else "10.00"))
            self.assertEqual(item["source_time"], DAY+"T15:30:00+08:00")
            self.assertEqual(parse_timestamp(item["received_time"]), self.at)
            self.assertNotIn("raw_close", json.dumps(report))
            copy = self.db.with_suffix(".restored")
            backup(self.db, copy)
            self.assertEqual(public_reviews(copy, self.at, False), [review])
            self.assertEqual(verify_archive(copy)["runs"], 1)

    def add_second(self):
        key = "SH:stock:609998"
        stocks = self.replies["context"]["master"]["securities"]
        stocks[key] = dict(stocks[self.entity], name="合成第二股", is_st=True)
        ev = self.snapshot["evidence"]
        ev.append(dict(ev[0], entity_id=key, name="合成第二股", is_st=True))
        self.replies["reference"]["closes"][key] = 11
        self.replies["reference"]["reference_closes"][key] = 10
        other = deepcopy(self.replies["daily"])
        other.update(code=key[-6:], time=153010)
        other["snap"][0] = "合成第二股"
        return key, other

    def test_explicit_hold_fills_only_unpinned_groups_without_repeating_a_full_request(self):
        self.profile()
        first, extra = self.add_second()
        stored = self.replies["daily"]
        self.routes["daily_fallback"] = dict(self.routes["daily"], url=self.url+"daily_fallback", batch_size=1)
        self.replies["daily_fallback"] = lambda q: extra if q["entity_id"] == [first] else stored
        self.csv_reply()
        self.routes["daily"]["batch_size"] = 1
        self.replies["daily"] = ("120", 429)
        result = self.cycle()
        self.assertEqual((result["state"], result["rows"], result["eligible"]), ("new", 2, 1))
        self.assertEqual([(k, q["entity_id"]) for k, q in self.calls if k in ("daily", "daily_fallback")],
                         [("daily", [first]), ("daily_fallback", [first]), ("daily_fallback", [self.entity])])
        self.calls.clear()
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle()["state"], "complete")
        self.assertFalse(self.calls)

    def test_partial_group_resumes_and_uses_the_first_receipt(self):
        self.profile()
        other, second = self.add_second()
        self.routes["daily"]["min_interval_ms"] = 400
        self.routes["daily_fallback"] = endpoint(self.url+"daily_fallback", "unit-local", "unit-primary")
        self.replies["daily_fallback"] = 503
        self.at -= timedelta(seconds=4)
        first = self.at
        self.assertEqual(self.cycle()["state"], "waiting")
        self.assertEqual(self.calls[1][1]["entity_id"], [other, self.entity])
        self.at += timedelta(seconds=1)
        self.replies["daily"] = 503
        self.assertEqual(self.cycle()["state"], "unavailable")
        self.assertFalse(self.db.exists())
        self.at += timedelta(seconds=3)
        self.replies["daily"] = [second, second]
        self.assertEqual(self.cycle()["eligible"], 1)
        rows = public_runs(self.db, self.at, False)[0]["rows"]
        by_id = {r["entity_id"]: r for r in rows}
        self.assertEqual([q["entity_id"] for name, q in self.calls if name == "daily"],
                         [[other, self.entity], [other], [other]])
        self.assertNotIn("daily_fallback", [name for name, _ in self.calls])
        self.assertEqual(by_id[other]["status"], "blocked")
        self.assertEqual(parse_timestamp(by_id[self.entity]["received_time"]), first)
        self.assertEqual(parse_timestamp(by_id[other]["received_time"]), self.at)
        self.assertEqual(len(public_reviews(self.db, self.at, False)[0]["rows"]), 2)

    def test_unavailable_before_first_receipt_switches_once_to_exchange(self):
        for status in (429, 502, 503, 504):
            with self.subTest(status=status):
                self.profile()
                self.db = self.db.with_name(f"{status}.sqlite")
                self.calls.clear()
                self.routes["daily_fallback"] = dict(self.routes["daily"], url=self.url+"daily_fallback")
                self.routes["daily"] = endpoint(self.url+"daily", "unit-local", "unit-primary")
                self.replies["daily_fallback"], self.replies["daily"] = self.replies["daily"], status
                self.assertEqual(self.cycle()["eligible"], 1)
                self.assertEqual(self.cycle()["state"], "complete")
                self.assertEqual([k for k, _ in self.calls],
                                 ["context", "daily", "daily_fallback", "daily_inputs", "reference"])
                self.assertEqual(list_runs(self.db, self.at)[0]["source"], "SSE")

    def test_restricted_notice_retries_only_the_supplement_without_redownloading_the_exchange_close(self):
        self.profile()
        self.plan["sources"].append("TickFlow")
        for source in ("TickFlow", "unit-unapproved"):
            with self.subTest(source=source), patch.dict(self.snapshot["evidence"][0]["announcements"], source=source):
                result = self.cycle()
                self.assertEqual(result["state"], "rejected")
                self.assertNotIn("daily_inputs", Reader(self.db, self.plan, lambda: self.at).state["receipts"])
                self.at = parse_timestamp(result["next"])
        self.assertEqual(self.cycle()["eligible"], 1)
        self.assertEqual([k for k, _ in self.calls], ["context", "daily"] + ["daily_inputs"] * 3 + ["reference"])

    def test_wrong_code_date_name_or_conflict_prevents_any_price_confirmation(self):
        self.profile()
        first = self.replies["daily"]
        conflict = deepcopy(first)
        conflict["snap"][13] = 210
        wrong_name = deepcopy(first)
        wrong_name["snap"][0] = "合成异股"
        for bad in (dict(first, code="600001"), dict(first, date=20260706), wrong_name):
            self.replies["daily"] = bad
            self.assertEqual(self.cycle()["state"], "rejected")
            self.at += timedelta(seconds=30)
        self.replies["daily"] = [first, conflict]
        self.assertEqual(self.cycle()["state"], "conflict")
        self.assertNotIn("reference", [k for k, _ in self.calls])
        self.assertFalse(self.db.exists())

    def test_reference_keeps_each_exchange_time_and_cannot_be_relabelled_as_primary(self):
        self.profile()
        other, raw = self.add_second()
        self.routes["reference"] = dict(self.routes["daily"], url=self.url+"reference")
        with self.assertRaises(ValueError):
            validate(self.plan)
        self.routes["daily"] = endpoint(self.url+"daily", "unit-local", "unit-primary")
        self.routes.pop("daily_inputs")
        self.replies["reference"] = [self.replies["daily"], raw]
        self.snapshot["observations"] = [dict(schema_version=0, entity_id=key, quality="available",
            source="unit-local", source_time=DAY+"T15:30:00+08:00", received_time=self.at.isoformat(),
            payload=dict(entity_id=key, batch_id=self.plan["batch_id"], trade_date=DAY, trade_status="traded",
                         close_cny_unadjusted=11, reference_close_cny=10)) for key in (self.entity, other)]
        self.replies["daily"] = dict(snapshot=self.snapshot, quote_origin=dict(upstream="unit-primary",
                                                                           evidence_ref="unit-row"))
        self.assertEqual(self.cycle()["state"], "new")
        items = public_runs(self.db, self.at, False)[0]["rows"]
        self.assertEqual({r["entity_id"]:r["benchmark_clock"]["source_time"] for r in items},
                         {other: DAY+"T15:30:10+08:00", self.entity: DAY+"T15:30:00+08:00"})
        ref, data = json.loads(list_runs(self.db, self.at)[0]["frozen_inputs"])
        self.assertEqual(ref["benchmark"]["source_time"], DAY+"T15:30:00+08:00")
        ref["benchmark"]["clocks"][other]["source_time"] = DAY+"T14:59:59+08:00"
        with self.assertRaisesRegex(ValueError, "逐股"):
            verify_daily(ref, data["observations"], require_independent=True)

    def csv_reply(self, leg="daily"):
        self.plan["sources"].append("BaoStock")
        self.routes[leg] = dict(self.routes["daily"], url=self.url+leg, source="BaoStock",
                                upstream="BaoStock", format="baostock-day")
        csv = table(dict(BASE, date=DAY, code="sh.609999", volume="500000", amount="5000000",
                         close="11", high="11", turn="2"))
        self.replies[leg] = "text/csv", csv
        return sha256(csv).hexdigest()

    def publication(self, digest):
        ev = self.snapshot["evidence"][0]
        payload = dict(entity_id=self.entity, trade_date=DAY, batch_id=ev["batch_id"],
                       upstream="BaoStock", raw_sha256=digest, evidence_ref="fictional-publication",
                       trading_scope="full_day")
        pub = dict(schema_version=0, entity_id=self.entity, source="BaoStock", quality="available",
                   source_time=DAY+"T15:30:00+08:00", received_time=self.at.isoformat(), payload=payload)
        self.replies["daily_inputs"]["publications"] = {self.entity: pub}
        return payload

    def test_duplicate_conflict_survives_restart_and_exhausted_primary_quota(self):
        self.profile()
        self.routes["daily"]["daily_limit"] = 1
        self.publication(self.csv_reply("daily_fallback"))
        first = self.replies["daily"]
        other = deepcopy(first)
        other["snap"][13] = 210
        self.replies["daily"] = [first, other]
        self.assertEqual(self.cycle()["state"], "conflict")
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle()["state"], "conflict")
        self.assertEqual([k for k, _ in self.calls], ["context", "daily"])
        self.assertFalse(self.db.exists())

    def test_matching_close_does_not_override_conflicting_venue_evidence(self):
        self.profile()
        self.routes["reference"] = dict(self.routes["daily"], url=self.url+"reference")
        raw = self.replies["reference"] = self.replies["daily"]
        raw["snap"][4:6] = [5_000_000, 500_000]
        raw["snap"][11] = 9.8
        raw["snap"][19:21] = [0, 0]
        self.publication(self.csv_reply())
        self.assertEqual(self.cycle()["eligible"], 1)
        for idx, change in enumerate(({4: 100_000, 5: 10_000}, {4: 4_999_999},
                                      {5: 500_001}, {11: 9.7}, {13: 201})):
            with self.subTest(change=change):
                self.db = self.db.with_name(f"mismatch-{idx}.sqlite")
                self.replies["reference"] = deepcopy(raw)
                for col, value in change.items():
                    self.replies["reference"]["snap"][col] = value
                self.assertEqual(self.cycle()["state"], "conflict")
                self.assertFalse(self.db.exists())

    def use_exchange_check(self, source="SSE", price_time="15:30:00"):
        self.profile(source)
        self.routes["reference"] = dict(self.routes["daily"], url=self.url+"reference")
        self.replies["reference"] = self.replies["daily"]
        self.routes["daily"] = endpoint(self.url+"daily", "unit-local", "unit-primary")
        del self.routes["daily_inputs"]
        scope = dict(entity_id=self.entity, trade_date=DAY, batch_id=self.plan["batch_id"])
        quote = dict(schema_version=0, entity_id=self.entity, quality="available", source="unit-local",
                     source_time=ts(price_time), received_time=ts("15:31:00"))
        self.snapshot["observations"] = [dict(quote, payload=dict(scope, trade_status="traded",
            close_cny_unadjusted=11, reference_close_cny=10))]
        info = dict(scope, upstream="unit-primary", evidence_ref="synthetic-daily-bar", known_at=ts("15:34:00"),
                    currency="CNY", volume_unit="share", price_basis="unadjusted")
        bar = dict(info, open=10, high=11, low=9, close=11, volume=500_100, upper_limit=11, lower_limit=9, limit_pct=10)
        ev, = self.snapshot["evidence"]
        ev.update(amount_unit="CNY", amount=5_000_000, turnover_pct=2,
                  bar=dict(quote, source_time=ts("15:30:00"), payload=bar))
        self.replies["daily"] = dict(snapshot=self.snapshot, quote_origin=dict(
            upstream="unit-primary", evidence_ref="isolated-source"))
        return ev, dict(quote, payload=dict(info, trade_status="traded", bars=[dict(
            end=ts("15:00:00"), open=10, high=11, low=9, close=11, volume=500_000, amount=4_998_900)]))

    def test_exchange_checks_components_minutes_and_disclosed_limits_even_when_only_a_benchmark(self):
        for source in ("SSE", "SZSE"):
            for case in ("match", "split", "amount", "volume", "limit", "no_bar"):
                if case == "limit" and source == "SZSE":
                    continue  # This original has no published limits.
                with self.subTest(source=source, case=case):
                    self.db = self.db.with_name(f"{source}-{case}.sqlite")
                    ev, minutes = self.use_exchange_check(source)
                    point, = minutes["payload"]["bars"]
                    ev["minutes"] = minutes
                    if case == "split":
                        ev["amount_parts"] = dict(auction_cny=5_000_000, after_hours_cny=0, total_wan_cny=500)
                    elif case in ("amount", "no_bar"):
                        point.update(amount=5_000_000)
                        if case == "no_bar":
                            del ev["bar"]
                    elif case == "volume":
                        point.update(volume=500_100)
                    elif case == "limit":
                        ev["bar"]["payload"].update(upper_limit=12, lower_limit=8, limit_pct=20)
                    if case != "match":
                        self.assertEqual(self.cycle()["state"], "conflict")
                        self.assertFalse(self.db.exists())
                        continue
                    self.assertEqual(self.cycle()["state"], "new")
                    report, = public_runs(self.db, self.at, False)
                    self.assertNotIn("exchange_rows", json.dumps(report))
                    ref, data = json.loads(list_runs(self.db, self.at)[0]["frozen_inputs"])
                    row = ref["benchmark"]["exchange_rows"][self.entity]
                    for key, change in (("batch_id", "other"), ("entity_id", "SH:stock:605556"),
                                        ("received_time", ts("15:31:00")), ("source", "unit-other")):
                        with patch.dict(row, {key: change}), self.assertRaises(ValueError):
                            verify_daily(ref, data["observations"], require_independent=True)

    def test_board_and_post_close_review_share_the_verified_original_not_the_price_time(self):
        from tianshu.pool_archive import public_pools

        for price_time, amount in (("15:00:00", 4_998_900), ("15:30:00", 4_998_900), ("15:00:00", 5_000_000)):
            with self.subTest(price_time=price_time, amount=amount):
                self.db = self.db.with_name(f"closing-{price_time[3:5]}-{amount}.sqlite")
                self.use_exchange_check(price_time=price_time)
                self.plan["closing_at"] = "15:01:00"
                context = self.replies["context"]
                master = deepcopy(context["master"])
                master["securities"][self.entity].update(
                    reference_close_cny=10, limit_up_cny=11, limit_down_cny=9, trade_status="active")
                board = dict(first_at=ts("10:00:00"), last_at=ts("10:00:00"), sealed=True,
                             seal_shares=100, breaks=0, previous_streak=0, sector_streak=1, amount_cny=amount)
                item = packet(self.entity, "15:00:00", "close", 11, board=board, end="16:00:00")
                del item["received_time"]
                item["source"] = context["calendar"]["source"]
                item["payload"].update(upstream=self.routes["context"]["upstream"], reference_close_cny=10,
                                       batch_id=self.plan["batch_id"])
                context["closing"] = dict(master=master, observations=[item], calendar=dict(
                    context["calendar"], phase="收盘及盘后", ordinary_session=True, rules_version="local"))
                finish, self.at = self.at, parse_timestamp(ts("15:01:00"))
                self.assertEqual(self.cycle()["state"], "waiting")
                self.at = finish
                if amount == 5_000_000:
                    self.assertEqual(self.cycle()["state"], "rejected")
                    self.assertFalse(public_runs(self.db, self.at, False))
                    continue
                self.assertEqual(self.cycle()["state"], "new")
                copy = self.db.with_suffix(".restored")
                backup(self.db, copy)
                review, = public_reviews(copy, self.at, False)
                row, = public_runs(copy, self.at, False)[0]["rows"]
                self.assertEqual(row["amount"], "5000000")
                self.assertEqual(review["ladder"], [dict(members=[self.entity], streak=1)])
                pools = public_pools(copy, self.at, False, row["signal_id"], row["snapshot_id"])
                chart = next(p for p in pools["pools"] if p["name"] == "涨停图谱")
                self.assertEqual([r["entity_id"] for r in chart["members"]], [self.entity])
                self.assertNotIn("raw_close", json.dumps([review, pools, row]))

    def add_szse(self):
        data, ref, rights = exchange_fixture("SZSE")
        stock, = data["evidence"]
        key = stock["entity_id"]
        self.snapshot["evidence"].append(stock)
        self.replies["context"]["master"]["securities"].update(rights["master"]["securities"])
        for k in ("closes", "reference_closes"):
            self.replies["reference"][k].update(ref[k])
        self.plan["sources"].append("SZSE")
        self.routes["daily_fallback"] = endpoint(self.url+"daily_fallback", "SZSE", "SZSE") | dict(
            format="szse-close", batch_size=10)
        self.replies["daily_fallback"] = data["observations"][0]["raw_close"]
        return key

    def test_mixed_venues_are_requested_once_and_keep_real_attribution_through_charts(self):
        self.profile()
        key = self.add_szse()
        self.assertEqual(self.cycle()["state"], "new")
        self.assertEqual([(k, q["entity_id"]) for k,q in self.calls if "entity_id" in q],
                         [("daily", [self.entity]), ("daily_fallback", [key])])
        report, = public_runs(self.db, self.at, False)
        self.assertEqual(report["quote_sources"], ["SSE", "SZSE"])
        for item in report["rows"]:
            expected = "SZSE" if item["entity_id"] == key else "SSE"
            self.assertEqual(item["quote_source"], expected)
            chart = read_chart(self.db, self.at, False, item["signal_id"], item["snapshot_id"])
            self.assertEqual(chart["points"][0]["close_source"], expected)
        self.assertNotIn("evidence_ref", json.dumps(report))
        ref, doc = json.loads(list_runs(self.db, self.at)[0]["frozen_inputs"])
        origins = ref["quote_origin"]["origins"]
        self.assertEqual(set(origins), {self.entity, key})
        for wrong in (dict(origins[key], source="SSE"), dict(origins[key], upstream="unit-secondary"),
                      dict(origins[key], evidence_ref=ref["benchmark"]["evidence_ref"])):
            bad = deepcopy(ref)
            bad["quote_origin"]["origins"][key] = wrong
            with self.assertRaises(ValueError):
                verify_daily(bad, doc["observations"], require_independent=True)

    def test_only_the_outstanding_stock_switches_on_transport_failure(self):
        self.profile()
        self.publication(self.csv_reply("daily_fallback"))
        first, raw = self.add_second()
        self.replies["daily"] = lambda q: raw if first in q["entity_id"] else 503
        original = self.replies["reference"]
        self.replies["reference"] = 503
        self.assertEqual(self.cycle()["state"], "unavailable")
        self.replies["reference"] = original
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle()["state"], "new")
        self.assertEqual([(k, q["entity_id"]) for k,q in self.calls if "entity_id" in q],
                         [("daily", [first, self.entity]), ("daily", [self.entity]),
                          ("daily_fallback", [self.entity])])
        rows = public_runs(self.db, self.at, False)[0]["rows"]
        self.assertEqual({r["entity_id"]: r["quote_source"] for r in rows},
                         {first: "SSE", self.entity: "BaoStock"})
        self.assertEqual(len(public_reviews(self.db, self.at, False)[0]["rows"]), 2)

    def test_mixed_reference_preserves_each_venue_and_cannot_reuse_a_quote_upstream(self):
        self.profile()
        key = self.add_szse()
        for k in ("daily", "daily_fallback"):
            ref = k.replace("daily", "reference")
            self.routes[ref] = dict(self.routes.pop(k), url=self.url+ref)
            self.replies[ref] = self.replies.pop(k)
        self.routes["daily"] = endpoint(self.url+"daily", "unit-local", "unit-primary")
        self.routes.pop("daily_inputs")
        self.snapshot["observations"] = [dict(schema_version=0, entity_id=e, quality="available",
            source="unit-local", source_time=DAY+"T15:00:00+08:00", received_time=self.at.isoformat(),
            payload=dict(entity_id=e, batch_id=self.plan["batch_id"], trade_date=DAY, trade_status="traded",
                         close_cny_unadjusted=11, reference_close_cny=10)) for e in (self.entity, key)]
        self.replies["daily"] = dict(snapshot=self.snapshot, quote_origin=dict(upstream="unit-primary",
                                                                           evidence_ref="unit-row"))
        self.assertEqual(self.cycle()["state"], "new")
        rows = public_runs(self.db, self.at, False)[0]["rows"]
        self.assertEqual({r["entity_id"]: r["benchmark_clock"]["source"] for r in rows},
                         {self.entity: "SSE", key: "SZSE"})
        self.routes["daily"].update(upstream="SZSE")
        with self.assertRaises(ValueError):
            validate(self.plan)

    def test_date_and_auction_close_cannot_certify_final_turnover(self):
        self.profile()
        payload = self.publication(self.csv_reply())
        pub = self.replies["daily_inputs"]["publications"][self.entity]
        pub["source_time"] = DAY+"T15:00:00+08:00"
        self.assertEqual(self.cycle()["state"], "rejected")
        pub["source_time"] = DAY+"T15:30:00+08:00"
        payload["trading_scope"] = "auction"
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle()["state"], "rejected")
        self.assertFalse(self.db.exists())
        self.assertNotIn("reference", [k for k, _ in self.calls])

    def native_day(self, local):
        self.profile()
        if local:
            source, provider, wire, version = "tdx-tq", "tdx", "tdx-tq-day", "1.3.6"
            point = dict(Date=[DAY.replace("-", "")], Time=["0"], ErrorId="0", ForwardFactor=["1.0"],
                         Open=["10.00"], High=["11.00"], Low=["9.80"], Close=["11.00"],
                         Volume=["500000.00"], Amount=["500.00"], VolInStock=["0"])
            code = self.entity[-6:] + ".SH"
            body = dict(id=1, result=dict(ErrorId="0", has_more=False, KlinePaged=True, stock_total=1,
                         stock_page_count=1, stock_page_index=0, KlineTotal={code: 1}, Value={code: point}))
            self.routes["daily"]["url"] = "http://127.0.0.1:17709/"
            self.snapshot["evidence"][0].update(amount_unit="CNY",
                amount_parts=dict(auction_cny=5000000, after_hours_cny=1100, total_wan_cny=500.11),
                turnover_pct=2)
        else:
            source, provider, wire, version = "stock_zh_a_hist_em", "eastmoney", "akshare-day-em", "1.21.3"
            body = [dict(日期=DAY, 股票代码=self.entity[-6:], 开盘=10, 最高=11, 最低=9.8, 收盘=11,
                         成交量=5000, 成交额=5000000, 振幅=12, 涨跌幅=10, 涨跌额=1, 换手率=2)]
            self.replies["daily"] = body
        self.plan["sources"] += [source, provider]
        self.routes["daily"].update(format=wire, source=source, upstream=provider, version=version)
        proof = self.publication(sha256(json.dumps(body).encode()).hexdigest())
        pub = self.replies["daily_inputs"]["publications"][self.entity]
        pub.update(source=source)
        proof.update(upstream=provider, price_basis="unadjusted", version=version, reference_close_cny=10,
                     volume_shares=500100 if local else 500001, bar_scope="auction" if local else "full_day")
        if local:
            proof.update(after_hours_shares=100, auction_amount_basis="exact_wan")
        return body, proof

    def test_tq_one_real_request_shape_no_forward_fill_or_double_count(self):
        from tests.test_basic_quotes import loopback_tq
        body, proof = self.native_day(True)
        received = loopback_tq(self, lambda req: body)
        self.assertEqual(self.cycle()["state"], "new")
        self.assertEqual(self.cycle()["state"], "complete")
        self.assertEqual(received, [("/", dict(id=1, method="get_market_data",
            params=dict(period="1d", count=1, dividend_type="none", stock_list=["609999.SH"],
                        fill_data=False, end_time="20260707")))])
        report, = public_runs(self.db, self.at, False)
        row, = report["rows"]
        self.assertEqual((row["bar"]["volume"], row["price"], row["turnover"]), ("500100", "11.00", "2"))
        self.assertEqual(row["source_time"], DAY+"T15:30:00+08:00")
        self.assertEqual(public_reviews(self.db, self.at, False)[0]["rows"][0]["signal_id"], row["signal_id"])
        self.assertNotIn(proof["raw_sha256"], json.dumps(report))
        self.assertNotIn("17709", json.dumps(report))

    def test_tq_benchmark_cannot_reuse_a_group_receipt_or_its_publication(self):
        from tests.test_basic_quotes import loopback_tq
        body, proof = self.native_day(True)
        received = loopback_tq(self, lambda req: body)
        for field in ("raw_sha256", "evidence_ref"):
            with self.subTest(field=field):
                self.db = self.db.with_name(field + ".sqlite")
                self.replies["reference"]["benchmark"]["evidence_ref"] = proof[field].upper()
                self.assertEqual(self.cycle()["state"], "conflict")
                self.assertEqual(self.cycle()["state"], "conflict")
                self.assertFalse(self.db.exists())
        self.assertEqual(len(received), 2)
        self.assertEqual([k for k, _ in self.calls].count("daily_inputs"), 2)

    def tq_more(self, responses=None):
        from tests.test_basic_quotes import loopback_tq
        from tianshu.facts import _fingerprint
        body, _ = self.native_day(True)
        row, = self.snapshot["evidence"]
        del row["turnover_pct"], row["factors"]["fundFlowScore"]
        units = dict(Zjl_HB="wan_cny", Ltsz="yi_cny", Zsz="yi_cny", fHSL="percent")
        self.routes["tq_more"] = dict(self.routes["daily"], format="tdx-tq-more", fields=list(units))
        item = dict(HqDate="20260707", Zjl_HB="-10.00", Ltsz="58.10", Zsz="88.08", fHSL="2.00")
        lines = {"609999.SH": item}
        original = self.replies["daily_inputs"]["publications"][self.entity]
        payload = dict(entity_id=self.entity, trade_date=DAY, batch_id=row["batch_id"], upstream="tdx",
                       row_sha256=_fingerprint(lines), evidence_ref="unit-more", version="1.3.6",
                       units=units, trading_scope="full_day", value_basis="exact")
        pub = dict(original, payload=payload)
        self.replies["daily_inputs"]["tq_more"] = {self.entity: pub}

        def respond(req):
            if responses and req["method"] in responses:
                return responses[req["method"]]
            if req["method"] == "get_market_data":
                return body
            return dict(id=req["id"], result=dict(ErrorId="0", Value=lines))

        received = loopback_tq(self, respond)
        return received, item, pub

    def test_unavailable_optional_tq_method_does_not_cancel_a_verified_day(self):
        replies = {}
        received, _, _ = self.tq_more(replies)
        error = dict(code=-32601, message="Method not found")
        rpc = dict(id=2, error=error)
        unsupported = [(404, b""), (405, b""), (501, b""), rpc, dict(rpc, jsonrpc="2.0")]
        for i, response in enumerate(unsupported):
            with self.subTest(response=response):
                self.db = self.db.with_name(f"unsupported-{i}.sqlite")
                replies["get_more_info_batch"] = response
                # Losing another source after the optional request must not
                # spend another slot on this method when the batch resumes.
                with patch.dict(self.replies, daily_inputs=503):
                    self.assertEqual(self.cycle()["state"], "unavailable")
                self.at += timedelta(seconds=6)
                self.snapshot["evidence"][0]["known_at"] = self.at.isoformat()
                self.replies["reference"]["as_of"] = self.at.isoformat()
                self.assertEqual(self.cycle()["state"], "new")
                self.assertEqual(self.cycle()["state"], "complete")
                report, = public_runs(self.db, self.at, False)
                row, = report["rows"]
                self.assertEqual((row["status"], row["turnover"]), ("observe", None))
                self.assertNotIn("measurements", row)
                review, = public_reviews(self.db, self.at, False)
                self.assertEqual(review["rows"][0]["signal_id"], row["signal_id"])
        self.assertEqual([r[1]["method"] for r in received],
                         ["get_market_data", "get_more_info_batch"] * len(unsupported))
        invalid = [(404, b'{"result":{"Value":{}}}'), dict(rpc, id=1), dict(rpc, result={"Value": {}}),
                   dict(rpc, error=dict(error, code=-32602)), dict(rpc, error=dict(error, data={"fHSL": "2"}))]
        for method, responses in (("get_more_info_batch", invalid), ("get_market_data", [(404, b""), dict(rpc, id=1)])):
            for i, response in enumerate(responses):
                with self.subTest(method=method, response=response):
                    self.db = self.db.with_name(f"{method}-{i}.sqlite")
                    replies[method] = response
                    self.assertEqual(self.cycle()["state"], "rejected")
                    self.assertFalse(self.db.exists())

    def test_tq_fields_share_daily_budget_and_bind_exact_measures_but_never_a_score(self):
        received, _, pub = self.tq_more()
        for key in ("daily", "tq_more"):
            self.routes[key]["min_interval_ms"] = 500
        self.assertEqual(self.cycle()["state"], "waiting")
        self.at += timedelta(milliseconds=500)
        self.snapshot["evidence"][0]["known_at"] = self.at.isoformat()
        reference = self.replies.pop("reference")
        self.replies["reference"] = 503
        self.assertNotEqual(self.cycle()["state"], "new")
        self.assertEqual(len(received), 2)
        self.replies["reference"] = reference
        self.at += timedelta(seconds=5)
        self.assertEqual(self.cycle()["state"], "new")
        self.assertEqual(self.cycle()["state"], "complete")
        self.assertEqual(len(received), 2)
        self.assertEqual(received[1], ("/", dict(id=2, method="get_more_info_batch", params=dict(
            stock_list=["609999.SH"], field_list=["HqDate", "Zjl_HB", "Ltsz", "Zsz", "fHSL"], return_df=False))))
        self.assertEqual([k for k, _ in self.calls].count("daily_inputs"), 1)
        run, = list_runs(self.db, self.at)
        _, snapshot = json.loads(run["frozen_inputs"])
        ev, = snapshot["evidence"]
        expected = dict(main_inflow_cny=-100_000, float_cap_cny=5_810_000_000, total_cap_cny=8_808_000_000)
        for name, value in expected.items():
            supplement = ev["measurements"][name]
            self.assertEqual(supplement["payload"][name], value)
            self.assertEqual(supplement["source_time"], pub["source_time"])
        self.assertNotIn("fundFlowScore", ev["factors"])
        view, = public_runs(self.db, self.at, False)
        row, = view["rows"]
        self.assertEqual((row["turnover"], row["status"]), ("2.00", "observe"))
        self.assertEqual(row["measurements"]["main_inflow_cny"]["value"], "-100000.00")
        from tianshu.pool_archive import public_pools
        pool = public_pools(self.db, self.at, False, row["signal_id"], row["snapshot_id"])
        flow, = [v for v in pool["rows"][0]["candidate_values"] if v["key"] == "flow"]
        self.assertTrue(flow["version"].endswith("-tdx"))
        self.assertAlmostEqual(float(flow["value"]), -10000000/float(run["rows"][0]["amount"]))
        self.assertIn("资金强度", "".join(row["reasons"]))
        self.assertNotIn(pub["payload"]["row_sha256"], json.dumps(view))
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_tq_fields_cannot_borrow_day_bar_time_units_or_unsupported_permissions(self):
        received, item, pub = self.tq_more()
        route = self.routes["tq_more"]
        for invalid in (dict(fields=["Zjl"]), dict(fields=["SafeValue"]), dict(version="1.3.7"),
                        dict(batch_size=101), dict(daily_limit=13), dict(url=self.url+"wrong")):
            with patch.dict(route, invalid), self.assertRaises(ValueError):
                validate(self.plan)
        proof = pub["payload"]
        for i, (target, change) in enumerate((
                (pub, dict(source_time=DAY+"T15:00:00+08:00")), (proof, dict(units={"Zjl_HB": "CNY"})),
                (proof, dict(value_basis="rounded")), (proof, dict(row_sha256="0"*64)),
                (proof, dict(batch_id="another")), (item, dict(HqDate="20260706")), (item, dict(Zjl="5")))):
            self.db = self.db.with_name(f"wrong-{i}.sqlite")
            with self.subTest(change=change), patch.dict(target, change):
                self.assertEqual(self.cycle()["state"], "rejected")
                self.assertFalse(self.db.exists())
        received.clear()
        for name in ("quota", "no-proof"):
            self.db = self.db.with_name(name+".sqlite")
            if name == "quota":
                route["daily_limit"] = self.routes["daily"]["daily_limit"] = 1
            else:
                route["daily_limit"] = self.routes["daily"]["daily_limit"] = 2
                del self.replies["daily_inputs"]["tq_more"]
            self.assertEqual(self.cycle()["state"], "new")
            run, = list_runs(self.db, self.at)
            self.assertIsNone(run["rows"][0]["turnover"])
            self.assertNotIn("measurements", json.loads(run["frozen_inputs"])[1]["evidence"][0])
        self.assertEqual([r[1]["method"] for r in received],
                         ["get_market_data", "get_market_data", "get_more_info_batch"])

    def test_quote_cannot_reuse_the_fallback_exchange_receipt(self):
        self.use_exchange_check()
        self.routes["reference_fallback"] = dict(self.routes["reference"], url=self.url+"reference_fallback")
        self.replies["reference_fallback"] = self.replies["reference"]
        self.routes["reference"] = endpoint(self.url+"reference", "unit-secondary", "unit-secondary")
        self.replies["reference"] = 503
        raw = json.dumps(self.replies["reference_fallback"]).encode()
        self.replies["daily"]["quote_origin"]["evidence_ref"] = sha256(raw).hexdigest()
        self.assertEqual(self.cycle()["state"], "conflict")
        self.assertEqual([k for k, _ in self.calls], ["context", "daily", "reference", "reference_fallback"])
        self.assertFalse(self.db.exists())

    def test_tq_raw_omissions_use_only_the_same_master_never_replace_explicit_unknowns(self):
        from tests.test_basic_quotes import loopback_tq
        body, _ = self.native_day(True)
        received = loopback_tq(self, lambda req: body)
        row, = self.snapshot["evidence"]
        for key in ("name", "sector", "is_st", "tradable"):
            del row[key]
        for change in (dict(source="tdx-tq"), dict(is_st=None), dict(tradable=1), dict(sector="")):
            with patch.dict(row, change):
                result = self.cycle()
                self.assertEqual(result["state"], "rejected")
                self.assertEqual(result["stage"], "daily_inputs")
                self.at = parse_timestamp(result["next"])
        self.assertNotIn("reference", [name for name, _ in self.calls])
        self.assertEqual(self.cycle()["state"], "new")
        self.assertEqual(len(received), 1)
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_partial_identity_never_overwrites_a_roster_conflict(self):
        self.profile()
        row, = self.snapshot["evidence"]
        del row["name"]
        with patch.dict(row, is_st=True):
            self.assertEqual(self.cycle()["state"], "conflict")
        self.at += timedelta(seconds=5)
        self.assertEqual(self.cycle()["state"], "conflict")
        self.assertFalse(self.db.exists())
        self.assertEqual([name for name, _ in self.calls], ["context", "daily", "daily_inputs"])

    def test_akshare_day_without_exact_shares_prior_or_source_clock_never_passes(self):
        body, proof = self.native_day(False)
        pub = self.replies["daily_inputs"]["publications"][self.entity]
        with patch.dict(pub, source_time=DAY+"T15:00:00+08:00"):
            result = self.cycle()
            self.assertEqual(result["state"], "rejected")
        for change in (dict(volume_shares=None), dict(volume_shares=500100), dict(price_basis="forward"),
                       dict(reference_close_cny=9), dict(bar_scope="auction"), dict(raw_sha256="other")):
            with patch.dict(proof, change):
                self.at = parse_timestamp(result["next"])
                result = self.cycle()
                self.assertEqual(result["state"], "rejected")
                self.assertFalse(self.db.exists())
        self.at = parse_timestamp(result["next"])
        self.assertEqual(self.cycle()["state"], "new")
        query, = [q for k, q in self.calls if k == "daily"]
        self.assertEqual((query["period"], query["start_date"], query["end_date"]),
                         (["daily"], ["20260707"], ["20260707"]))
        report, = public_runs(self.db, self.at, False)
        row, = report["rows"]
        self.assertEqual((row["bar"]["volume"], row["price"], row["turnover"]), ("500001", "11", "2"))
        self.assertEqual(row["source_time"], pub["source_time"])
        self.assertEqual(report["source"], "stock_zh_a_hist_em")
        clone = self.db.with_suffix(".restored")
        backup(self.db, clone)
        self.assertEqual(verify_archive(clone)["runs"], 1)

    def test_local_daily_rejects_undisclosed_rounding_after_hours_or_wrong_version(self):
        from tests.test_basic_quotes import loopback_tq
        body, proof = self.native_day(True)
        received = loopback_tq(self, lambda req: body)
        ev = self.snapshot["evidence"][0]
        ev["amount_parts"].update(auction_cny=5000001)
        for change in ({}, dict(auction_amount_basis="half_up_0.01_wan", after_hours_shares=0),
                       dict(auction_amount_basis="half_up_0.01_wan", version="1.3.5")):
            with patch.dict(proof, change):
                result = self.cycle()
                self.assertEqual(result["state"], "rejected")
                self.assertFalse(self.db.exists())
            self.at = parse_timestamp(result["next"])
        proof["auction_amount_basis"] = "half_up_0.01_wan"
        self.assertEqual(self.cycle()["state"], "new")
        self.assertEqual(len(received), 1)

    def test_tq_multi_stock_page_metadata(self):
        from tianshu.closing_rows import _dated_rows
        body, _ = self.native_day(True)
        result = body["result"]
        result["Value"]["600001.SH"] = result["Value"]["609999.SH"].copy()
        result["KlineTotal"]["600001.SH"] = 1
        result.update(stock_total=2, stock_page_count=2, next_stock_page_index=2, stock_page_size=100)
        pending = [self.entity, "SH:stock:600001"]
        parse = lambda: _dated_rows(json.dumps(body).encode(), "tdx-tq-day", DAY, pending)
        self.assertEqual(set(parse()), set(pending))
        for change in (dict(has_more=True), dict(stock_total=3), dict(stock_page_count=1),
                       dict(next_stock_page_index=1), dict(stock_page_index=1), dict(stock_page_size=1)):
            with patch.dict(result, change), self.assertRaises(ValueError):
                parse()

    def test_day_wrong_entity_date_page_or_conflicting_duplicate_stops(self):
        from tianshu.closing_rows import _dated_rows
        body, _ = self.native_day(True)
        item = body["result"]["Value"]["609999.SH"]
        for change in (dict(Date=["20260706"]), dict(Time=["150000"]), dict(Volume=["5000.2"]),
                       dict(High=["10"]), dict(ForwardFactor=[]), dict(ErrorId="1")):
            with patch.dict(item, change), self.assertRaises(ValueError):
                _dated_rows(json.dumps(body).encode(), "tdx-tq-day", DAY, [self.entity])
        for change in (dict(has_more=True), dict(stock_page_count=7), dict(stock_page_index=1),
                       dict(stock_page_size=False), dict(stock_page_size=0), dict(next_stock_page_index=3)):
            with patch.dict(body["result"], change), self.assertRaises(ValueError):
                _dated_rows(json.dumps(body).encode(), "tdx-tq-day", DAY, [self.entity])
        body, _ = self.native_day(False)
        for change in (dict(日期="2026-07-06"), dict(股票代码="000001"), dict(成交量=1.5), dict(换手率=0)):
            with self.assertRaises(ValueError):
                _dated_rows(json.dumps(body+[dict(body[0], **change)]).encode(), "akshare-day-em", DAY, [self.entity])

    def test_disclosed_split_caps_minutes_and_cannot_justify_impossible_amounts(self):
        from tests.test_charts import minutes
        for case in ("partial", "zero", "few", "minute", "edge", "match"):
            with self.subTest(case=case):
                self.db = self.db.with_name(case + ".sqlite")
                body, proof = self.native_day(False)
                value = 5_001_100 if case != "edge" else 500_100 * 11 - 1
                body[0].update(成交额=value, 成交量=5001)
                proof.update(raw_sha256=sha256(json.dumps(body).encode()).hexdigest(), volume_shares=500100)
                post = {"partial": 1, "zero": value, "few": 5_001_095}.get(case, 1100)
                ev = self.snapshot["evidence"][0]
                ev.update(amount_unit="CNY", amount_parts=dict(auction_cny=value-post, after_hours_cny=post,
                                                              total_wan_cny=(value + 50)//100 / 100))
                if case in ("match", "minute"):
                    item = ev["minutes"] = minutes()
                    item.update(entity_id=self.entity, source="unit-local", source_time=ts("15:00:00"),
                                received_time=ts("15:01:00"))
                    shares = 500001 if case == "minute" else 100
                    point = dict(end=ts("09:32:00"), open=9.9, high=9.9, low=9.9, close=9.9,
                                 volume=shares, amount=shares*99/10)
                    item["payload"].update(entity_id=self.entity, trade_date=DAY, batch_id=ev["batch_id"],
                                           upstream="unit-local", known_at=ts("15:02:00"), bars=[point])
                result = self.cycle()
                if case == "match":
                    self.assertEqual(result["state"], "new")
                    self.assertEqual(verify_archive(self.db)["runs"], 1)
                else:
                    self.assertIn(result["state"], ("conflict", "rejected"))
                    self.assertFalse(self.db.exists())

    def test_csv_alone_cannot_supply_the_missing_time_and_correct_evidence_is_reused(self):
        self.profile()
        digest = self.csv_reply()
        self.at -= timedelta(seconds=20)
        self.assertEqual(self.cycle()["state"], "rejected")
        self.assertFalse(self.db.exists())
        receipt = self.at
        payload = self.publication("wrong")
        self.at += timedelta(seconds=5)
        self.assertEqual(self.cycle()["state"], "rejected")
        payload["raw_sha256"] = digest
        self.at += timedelta(seconds=15)
        self.assertEqual(self.cycle()["eligible"], 1)
        row, = public_runs(self.db, self.at, False)[0]["rows"]
        self.assertEqual((row["bar"]["volume"], row["turnover"]), ("500000", "2"))
        self.assertEqual(parse_timestamp(row["received_time"]), receipt)
        self.assertEqual([k for k, _ in self.calls].count("daily"), 1)
        self.assertEqual(Reader(self.db, self.plan, lambda: self.at).state["budgets"]["baostock"]["count"], 1)

    def test_disjoint_wait_keeps_other_venue_and_rechecks_all_parts_before_replay(self):
        self.profile()
        key = self.add_szse()
        self.routes["daily"]["min_interval_ms"] = 1000
        reader = Reader(self.db, self.plan, lambda: self.at)
        reader.state["budgets"]["sse"] = dict(count=1, last=self.at.isoformat())
        reader.save()
        self.assertEqual(self.cycle()["state"], "waiting")
        self.assertEqual([k for k, _ in self.calls], ["context", "daily_fallback"])
        self.assertEqual(self.calls[-1][1]["entity_id"], [key])
        self.at += timedelta(seconds=2)
        # The Shanghai receipt arrived after the venue wait. Its supplemental
        # record cannot be complete before that actual receipt.
        next(r for r in self.snapshot["evidence"] if r["entity_id"] == self.entity)["known_at"] = self.at.isoformat()
        self.replies["reference"] = 503
        self.assertEqual(self.cycle()["state"], "unavailable")
        self.assertEqual([k for k, _ in self.calls], ["context", "daily_fallback", "daily",
                                                      "daily_inputs", "reference"])
        raw, = reader.path.parent.glob("*.daily_fallback-part-*")
        raw.write_bytes(raw.read_bytes() + b" ")
        self.at += timedelta(seconds=10)
        self.assertEqual(self.cycle()["state"], "rejected")
        self.assertEqual(len(self.calls), 5)
        self.assertFalse(self.db.exists())


class ProvenanceTests(TestCase):
    def test_all_sources_must_exist_at_historical_decision_and_paths_remain_private(self):
        from tests.test_session_selection import close_inputs
        from tianshu.pipeline import analyze
        from tianshu.archive import save
        data, ref, grant = close_inputs()
        data["mode"] = grant["mode"] = "historical"
        data["decision_at"] = ref["as_of"]
        ref["as_of"] = DAY + "T15:20:00+08:00"
        now = parse_timestamp(ref["as_of"])
        left, right = sorted(ref["closes"])
        first, known, later, last = (DAY + t + "+08:00" for t in
                                     ("T15:00:00", "T15:01:00", "T15:10:00", "T15:11:00"))
        ref["benchmark"].update(source="SSE", upstream="SSE", source_time=first, known_at=known,
            received_time=last, clocks={left: dict(source_time=first, received_time=known),
                                        right: dict(source_time=later, received_time=last)},
            origins={left: dict(source="SSE", upstream="SSE", evidence_ref="proof-a"),
                     right: dict(source="SZSE", upstream="SZSE", evidence_ref="proof-b")})
        private = "https://warehouse.example.invalid/local/quote-archive"
        grant["sources"] += ["SSE", "SZSE", private, "unit-third"]
        ref["quote_origin"]["origins"] = {
            left: dict(source=ref["source"], upstream=ref["quote_origin"]["upstream"], evidence_ref="q1"),
            right: dict(source=private, upstream="unit-third", evidence_ref="q2")}
        next(p for p in data["observations"] if p["entity_id"] == right)["source"] = private
        with self.assertRaisesRegex(ValueError, "逐股核价"):
            analyze(data, ref, now, grant)
        ref["benchmark"]["clocks"][right]["source_time"] = known
        with TemporaryDirectory() as directory:
            db = Path(directory) / "history.db"
            save(db, analyze(data, ref, now, grant), now)
            run, = public_runs(db, now, False)
            self.assertNotIn(private, json.dumps(run))
            row = next(r for r in run["rows"] if r["entity_id"] == right)
            self.assertEqual(row["quote_source"], "来源详见本机留档")
            self.assertEqual(row["benchmark_clock"]["received_time"], last)
