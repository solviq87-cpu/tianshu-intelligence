"""A synthetic clock and two in-memory replies. No external feed, identity or dispatch."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_collection import inputs
from tests.test_review import with_next
from tests.test_pool_input import DAY, research_record
from tianshu.archive import list_runs
from tianshu.auto_close import auto_close
from tianshu.facts import _previous
from tianshu.operations import operations_status, verify_archive
from tianshu.outbox import public_outbox
from tianshu.review import public_reviews
from tianshu.scheduler import run as schedule


class AutomaticCloseTests(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "business.sqlite"
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("须离线")))
        data, ref, self.permit, self.at = with_next()
        self.sources = {"daily": data, "reference": ref}
        self.now = self.at
        self.requests = []

    def fetch(self, kind):
        self.requests.append(kind)
        self.now += timedelta(seconds=1)
        return self.sources[kind]

    def collect(self, **options):
        return auto_close(self.db, self.permit, self.fetch, clock=lambda: self.now, **options)

    def test_scheduled_window_freezes_the_ratio_once_without_refetch_or_rescoring(self):
        days = [DAY]
        for _ in range(5):
            days.append(_previous(days[-1]))
        for day in reversed(days):
            data, ref, self.permit = research_record(day, last=day == DAY)
            data["mode"] = self.permit["mode"] = "daily"
            self.now = datetime.fromisoformat(ref["as_of"])
            self.sources.update(daily=data, reference=ref)
            result = self.collect()
            self.assertEqual(result["state"], "new")
        self.assertEqual(result["eligible"], 1)
        self.assertEqual(self.collect()["state"], "complete")
        self.assertEqual(self.requests, ["daily", "reference"] * 6)
        run = list_runs(self.db, self.now)[0]
        row, = run["rows"]
        self.assertEqual(row["derived"]["volume_ratio"]["value"], "2")
        review = public_reviews(self.db, self.now, False)[0]
        self.assertIn("突破", review["rows"][0]["hits"])
        self.assertIn("资金持续性", review["rows"][0]["research"])
        self.assertEqual(row["notification"], "待审核")
        self.assertEqual(verify_archive(self.db)["runs"], 6)

    def mixed_master(self):
        data, ref = self.sources["daily"], self.sources["reference"]
        stocks = self.permit["master"]["securities"]
        normal, = stocks
        warning, suspended, empty = "SZ:stock:990098", "SZ:stock:990097", "SZ:stock:990096"
        stocks[warning] = dict(stocks[normal], name="ST合成", is_st=True)
        stocks[suspended] = dict(stocks[normal], name="合成甲", trade_status="suspended", tradable=False)
        stocks[empty] = dict(stocks[normal], name="合成乙", trade_status="no_trade", tradable=False,
                             volume_shares=0, amount_cny=0, evidence_ref="unit-zero-volume")
        quote = deepcopy(data["observations"][0])
        quote["entity_id"] = quote["payload"]["entity_id"] = warning
        quote["payload"]["close_cny_unadjusted"] = ref["closes"][warning] = 98
        ref["reference_closes"][warning] = 100
        data["observations"].append(quote)
        data["evidence"].append(dict(data["evidence"][0], entity_id=warning, name="ST合成", is_st=True))
        market = data["market"]
        del market["scores"]["breadthScore"]
        breadth = market["breadth"] = deepcopy(market["next_session"])
        facts = breadth["payload"]
        del facts["calendar"], facts["securities"]
        facts.update(evidence_ref="unit-market-scope", universe_size=10, qualified_observed=8,
                     qualified_up=4, qualified_down=4, qualified_flat=0)
        return normal, warning, suspended, empty

    def test_daily_scheduler_preserves_exclusions_and_independent_market_denominator(self):
        normal, warning, suspended, empty = self.mixed_master()
        plan, replies, at = inputs("https://example.invalid/")
        ref = self.sources["reference"]
        replies["context"]["master"] = self.permit["master"]
        replies["daily"]["snapshot"] = self.sources["daily"]
        replies["reference"].update(closes=ref["closes"], reference_closes=ref["reference_closes"])

        def download(url, *_):
            kind = url.path[1:]
            self.requests.append(kind)
            return json.dumps(replies[kind]).encode()

        with patch("tianshu.collection._download", download):
            def cycle():
                return schedule(self.db, plan, once=True, clock=lambda: at)["close"]

            self.assertEqual(cycle()["state"], "new")
            self.assertEqual(cycle()["state"], "complete")
        self.assertEqual(self.requests, ["context", "daily", "reference"])
        saved, = list_runs(self.db, at)
        self.assertEqual(json.loads(saved["session_evidence"])[1], self.permit["master"])
        self.assertEqual({r["entity_id"]: r["reason"] for r in saved["excluded"]},
                         {suspended: "停牌", empty: "全天无成交"})
        self.assertEqual({r["entity_id"]: (r["status"], r["notification"]) for r in saved["rows"]},
                         {normal: ("eligible", "待审核"), warning: ("blocked", "不发送")})
        self.assertEqual((saved["breadth"]["qualified_observed"], saved["breadth"]["universe_size"]), (8, 10))
        review, = public_reviews(self.db, at, False)
        self.assertEqual(review["coverage"]["total"], 2)
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_exclusion_requires_its_own_proof_before_collection(self):
        _, _, suspended, empty = self.mixed_master()
        master = self.permit["master"]
        for entity, change in ((suspended, {"tradable": True}), (empty, {"amount_cny": 1}),
                               (empty, {"volume_shares": False}), (empty, {"evidence_ref": ""}),
                               (empty, {"trade_status": "unknown"})):
            with self.subTest(change=change), patch.dict(master["securities"][entity], change):
                with self.assertRaises(ValueError):
                    self.collect()
        with patch.dict(master, known_at="2026-09-30T14:59:59+08:00"), self.assertRaises(ValueError):
            self.collect()
        self.assertFalse(self.requests)
        self.assertFalse(self.db.exists())

    def test_traded_stock_cannot_disappear_or_be_replaced_by_an_exclusion(self):
        _, warning, _, empty = self.mixed_master()
        for failure in ("omit", "substitute", "reference", "coverage"):
            data, ref = deepcopy((self.sources["daily"], self.sources["reference"]))
            if failure == "omit":
                data["observations"].pop()
                data["evidence"].pop()
                del ref["closes"][warning], ref["reference_closes"][warning]
            elif failure == "substitute":
                data["observations"][-1]["entity_id"] = empty
            elif failure == "reference":
                ref["closes"][empty] = ref["reference_closes"][empty] = 100
            else:
                data["market"]["breadth"]["payload"]["universe_size"] = 8
            with self.subTest(failure=failure), self.assertRaises(ValueError):
                auto_close(self.db, self.permit, {"daily": data, "reference": ref}.__getitem__, clock=lambda: self.at)
        self.assertFalse(self.db.exists())

    def test_commit_selects_freezes_review_and_never_repeats_source_reads(self):
        original = deepcopy(self.sources)
        self.assertEqual(self.collect(), dict(state="new", rows=1, eligible=1))
        self.assertEqual(self.sources, original)
        run, = list_runs(self.db, self.now)
        self.assertEqual(run["as_of"], (self.at + timedelta(seconds=2)).isoformat())
        self.assertEqual(run["benchmark_time"], original["reference"]["benchmark"]["source_time"])
        self.assertEqual(run["rows"][0]["received_time"], original["daily"]["observations"][0]["received_time"])
        review, = public_reviews(self.db, self.now, False)
        self.assertEqual((review["state"], review["next_date"], review["coverage"]["candidates"]),
                         ("已冻结", "2026-10-08", 1))
        notification, = public_outbox(self.db, self.now, False)["items"]
        self.assertEqual(notification["state"], "待审核")
        self.assertEqual(notification["signal_id"], review["rows"][0]["signal_id"])
        self.now += timedelta(minutes=1)
        with patch("tianshu.auto_close.analyze", side_effect=AssertionError("重复判定")):
            self.assertEqual(self.collect(), dict(state="complete", rows=1, eligible=1))
        self.assertEqual(public_reviews(self.db, self.now, False), [review])
        self.assertEqual(self.requests, ["daily", "reference"])
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_missing_factor_does_not_create_a_candidate(self):
        del self.sources["daily"]["evidence"][0]["turnover_pct"]
        self.assertEqual(self.collect(), dict(state="new", rows=1, eligible=0))
        review, = public_reviews(self.db, self.now, False)
        self.assertEqual((review["rows"][0]["status"], review["coverage"]["candidates"]), ("observe", 0))
        self.assertEqual(public_outbox(self.db, self.now, False)["items"], [])

    def test_no_request_before_trade_day_scope_and_permission(self):
        calendar = self.permit["calendar"]
        for change in ({"mode": "historical"}, {"local_analysis_and_archive": False},
                       {"valid_until": self.at.isoformat()}, {"trade_date": "2026-09-29"},
                       {"sources": ["unit-local"]}, {"master": self.permit["master"] | {"securities": {}}},
                       {"calendar": calendar | {"is_open": False}},
                       {"calendar": calendar | {"known_at": (self.at + timedelta(minutes=1)).isoformat()}}):
            with self.subTest(scope=list(change)), self.assertRaises(ValueError):
                auto_close(self.db, self.permit | change, self.fetch, clock=lambda: self.now)
        self.now = self.at - timedelta(minutes=9)
        with self.assertRaises(ValueError):
            self.collect()
        self.assertEqual(self.requests, [])
        self.assertFalse(self.db.exists())

    def test_same_day_new_batch_or_changed_scope_cannot_reopen_an_existing_close(self):
        self.collect()
        for change in ({"batch_id": "new-batch"}, {"evidence_ref": "different"}, {"sources": ["unit-local", "x"]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                auto_close(self.db, self.permit | change, self.fetch, clock=lambda: self.now)
        self.assertEqual(self.requests, ["daily", "reference"])

    def test_recheck_deadline_during_collection_and_before_freezing(self):
        for limit in (1, 2):
            self.now = self.at
            self.requests.clear()
            self.permit["valid_until"] = (self.at + timedelta(seconds=limit)).isoformat()
            with self.assertRaises(ValueError):
                self.collect()
            self.assertEqual(len(self.requests), limit)
            self.assertFalse(self.db.exists())

        self.now = self.at
        self.permit["valid_until"] = (self.at + timedelta(seconds=3)).isoformat()
        times = iter(self.at + timedelta(seconds=i) for i in range(4))
        with self.assertRaisesRegex(ValueError, "写入前"):
            auto_close(self.db, self.permit, self.fetch, clock=times.__next__)
        self.assertEqual(verify_archive(self.db)["runs"], 0)
        self.assertEqual(public_reviews(self.db, self.now, False), [])

    def test_reference_cannot_claim_another_batch_upstream_price_or_time(self):
        ref = self.sources["reference"]
        other = ref["benchmark"]
        for change in ({"batch_id": "other"}, {"benchmark": other | ref["quote_origin"]},
                       {"closes": {next(iter(ref["closes"])): 999}},
                       {"as_of": (self.at + timedelta(days=1)).isoformat()},
                       {"as_of": (self.at - timedelta(seconds=1)).isoformat()}):
            self.sources["reference"] = ref | change
            with self.subTest(fields=list(change)), self.assertRaises(ValueError):
                self.collect()
            self.assertFalse(self.db.exists())

    def test_interrupted_review_resumes_from_first_receipts_without_extra_decision(self):
        with patch("tianshu.review.capture_review", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.collect()
        self.assertEqual(verify_archive(self.db)["runs"], 0)
        self.assertEqual(operations_status(self.db)["batches"]["unfinished"], 1)
        original = self.now
        self.now += timedelta(minutes=2)
        for lost in (lambda: None, self.at - timedelta(seconds=1), self.now + timedelta(seconds=1)):
            with self.assertRaises(ValueError):
                auto_close(self.db, self.permit, self.sources.__getitem__, clock=lambda: self.now,
                           decision_time=lost)
        restored = auto_close(self.db, self.permit, self.sources.__getitem__, clock=lambda: self.now,
                              decision_time=lambda: original)
        self.assertEqual(restored["state"], "resume")
        self.assertEqual(public_reviews(self.db, self.now, False)[0]["as_of"], original.isoformat())
        self.assertEqual(operations_status(self.db)["batches"]["unfinished"], 0)
        self.assertEqual(len(public_outbox(self.db, self.now, False)["items"]), 1)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("DELETE FROM close_reviews")
        with self.assertRaisesRegex(ValueError, "复盘"):
            self.collect()
        self.assertEqual(self.requests, ["daily", "reference"])
