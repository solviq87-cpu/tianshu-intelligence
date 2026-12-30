"""Fictional instruments and a disposable loopback delivery, never live stock data."""
from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from contracts.observation import parse_timestamp
from tests.test_baostock import BASE, table
from tests.test_collection import endpoint, feeds, inputs
from tests.test_workbench import exchange_fixture
from tianshu.archive import backup, list_runs
from tianshu.collection import Reader, validate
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
