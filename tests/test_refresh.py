"""Local file and synthetic-time trials. No feed access, approval or actual data."""

from contextlib import closing
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tests.test_session import A, B, C, BATCH, DAY, live_batch, packet, session_fixture, ts
from tianshu.refresh import check_refresh, public_refresh, refresh_local
from tianshu.session_store import ingest_session, public_session


class Clock:
    def __init__(self, stamp="10:00:02"):
        self.time = datetime.fromisoformat(ts(stamp))

    def __call__(self):
        self.time += timedelta(microseconds=10)
        return self.time


def seed():
    data, rights, now = session_fixture()
    for packet_ in data["observations"]:
        packet_["source"] = "unit-quote"
        packet_["payload"]["upstream"] = "unit-origin"
    data["mode"] = rights["mode"] = "intraday"
    rights["calendar"]["source"] = rights["master"]["source"] = "unit-book"
    rights.update(local_analysis_and_archive=True,
                  sources=["unit-book", "unit-quote", "unit-origin", "unit-fill", "unit-other"])
    return data, rights, now


def controls():
    return dict(trade_date=DAY, batch_id=BATCH, evidence_ref="private-controls",
                timeout_ms=5000, base_seconds=2, trip_after=2, probe_size=1,
                primary=dict(source="unit-quote", upstream="unit-origin"),
                fallback=dict(source="unit-fill", upstream="unit-other"))


class RefreshTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "test.sqlite"
        self.inbox = Path(temp.name) / "inbox"
        self.inbox.mkdir()
        self.policy, self.clock = controls(), Clock()

    def write(self, target, packets, route="primary", *, failure=None, stamp="10:00:01"):
        doc = dict(self.policy[route], trade_date=DAY, batch_id=BATCH, received_time=ts(stamp))
        if failure:
            doc.update(failure=failure, entities=packets, evidence_ref="private-failure")
        else:
            for item in packets:
                item["source"] = doc["source"]
                item["payload"]["upstream"] = doc["upstream"]
            doc.update(observations=packets)
        (self.inbox / target).write_text(json.dumps(doc), encoding="utf-8")

    def process(self):
        return refresh_local(self.db, self.policy, self.inbox, clock=self.clock)

    def test_event_focus_market_batches_and_idempotent_file_replay(self):
        ingest_session(self.db, *seed())
        quotes = [packet(e, "10:00:01", "trade", n) for n, e in enumerate((C, B, A), 101)]
        self.write("local.json", quotes + [quotes[0]])
        stats = self.process()
        self.assertEqual([b["lane"] for b in stats["batches"]], ["event", "focus", "market"])
        self.assertEqual([b["entities"] for b in stats["batches"]], [[A], [B], [C]])
        self.assertEqual(stats["accepted"], 3)
        self.assertEqual(public_refresh(self.db, self.clock(), False), stats)
        self.assertIsNone(public_refresh(self.db, self.clock(), True))
        self.assertNotIn("private-", json.dumps(stats))
        self.assertFalse(stats["formal"])
        self.assertEqual(self.process()["accepted"], 0)
        session = public_session(self.db, self.clock(), False)
        self.assertEqual(session["last_refresh"], public_refresh(self.db, self.clock(), False))
        self.assertEqual([r["price"] for r in session["rows"]], ["103", "102", "101"])
        self.assertEqual(session["rows"][0]["source_time"], ts("10:00:01"))
        with closing(sqlite3.connect(self.db)) as con:
            check_refresh(con)
            self.assertEqual(con.execute("SELECT count(*) FROM captures").fetchone(), (4,))
            con.execute("UPDATE local_refresh SET frozen='{}'")
            with self.assertRaises(ValueError):
                check_refresh(con)

    def test_explicit_failure_does_not_stop_another_batch_and_fallback_only_fills_gaps(self):
        ingest_session(self.db, *seed())
        self.write("first.json", [A], failure="rate_limit")
        self.write("next.json", [packet(B, "10:00:01", "trade", 101)])
        self.write("zeros.json", [packet(C, "10:00:01", "trade", 0)])
        self.write("backup.json", [packet(e, "10:00:01", "trade", 100) for e in (A, B, C)], "fallback")
        stats = self.process()
        self.assertEqual([b["status"] for b in stats["batches"]], ["rate_limit", "ok", "zero_fields", "ok"])
        self.assertEqual(stats["batches"][-1]["entities"], [C])
        self.assertEqual([r["price"] for r in public_session(self.db, self.clock(), False)["rows"]],
                         ["109", "101", "100"])
        self.assertEqual(self.process()["accepted"], 0)

    def test_trip_backoff_probe_and_recovery(self):
        ingest_session(self.db, *seed())
        self.policy.update(trip_after=1)
        self.write("outage.json", [A], failure="timeout")
        self.write("ignored.json", [packet(B, "10:00:01", "trade", 102)])
        report = self.process()
        self.assertEqual(report["circuits"]["primary"]["state"], "熔断")
        self.assertEqual(report["waiting"], [B, C])
        self.assertTrue(self.process()["backoff"])
        self.clock = Clock("10:00:05")
        self.write("recovery.json", [packet(A, "10:00:05", "trade", 101)], stamp="10:00:05")
        recovered = self.process()
        self.assertTrue(recovered["batches"][0]["probe"])
        self.assertEqual(recovered["circuits"]["primary"]["state"], "正常")
        self.assertEqual(recovered["accepted"], 1)

    def test_no_alias_unlicensed_or_mistimed_import(self):
        data, rights, now = seed()
        rights["sources"].extend(["上交所", "quote.sse.com.cn"])
        ingest_session(self.db, data, rights, now)
        for bad in ("unlicensed", "alias", "no_budget"):
            self.policy = controls()
            if bad == "alias":
                self.policy["primary"]["source"] = "上交所"
                self.policy["fallback"]["upstream"] = "quote.sse.com.cn"
            elif bad == "unlicensed":
                self.policy["primary"]["source"] = "not-listed"
            else:
                del self.policy["probe_size"]
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.process()
        self.policy = controls()
        self.write("expired.json", [packet(A, "10:00:01", "trade", 101, end="10:00:02")])
        self.write("late.json", [packet(B, "09:59:40", "trade", 100)], stamp="09:59:40")
        self.write("future.json", [packet(C, "10:00:04", "trade", 100)], stamp="10:00:04")
        report = self.process()
        self.assertEqual((report["discarded"], report["cancelled"], report["rejected"]), (1, 1, 1))
        self.assertFalse(report["batches"])
        self.clock = Clock("13:00:05")
        with self.assertRaises(ValueError):
            self.process()

    def test_cancelled_response_not_replayed_and_later_independent_fill(self):
        data, rights, now = seed()
        data["refresh"]["in_flight"] = {A: ts("10:00:01")}
        ingest_session(self.db, data, rights, now)
        self.write("late.json", [packet(A, "10:00:01", "trade", 101)])
        self.write("failure.json", [C], failure="conflict")
        first = self.process()
        self.assertEqual(first["cancelled"], 1)
        self.clock = Clock("10:00:03")
        self.write("patch.json", [packet(C, "10:00:03", "trade", 102)], "fallback", stamp="10:00:03")
        second = self.process()
        self.assertEqual(second["accepted"], 1)
        self.assertEqual(second["batches"][0]["entities"], [C])
        self.assertEqual(public_session(self.db, self.clock(), False)["rows"][0]["price"], "109")

    def test_one_fair_cursor_and_real_event_precedence(self):
        data, rights, now = seed()
        data.update(observations=[], focus=[])
        ingest_session(self.db, data, rights, now)
        self.write("move.json", [packet(C, "10:00:01", "move", "合成异动")])
        self.write("p.json", [packet(e, "10:00:01", "trade", 101) for e in (A, B, C)])
        first = self.process()
        self.assertEqual([b["entities"] for b in first["batches"]], [[C], [A]])
        self.assertEqual(first["waiting"], [B])
        self.assertEqual(self.process()["batches"][0]["entities"], [B])

    def test_refresh_keeps_other_batch_source_time_and_quarantines_conflicts(self):
        ingest_session(self.db, *live_batch("prior", "09:59:59", packet(A, "09:59:55", "trade", 102)))
        ingest_session(self.db, *seed())
        self.write("in.json", [packet(A, "09:59:52", "trade", 101, receipt="10:00:00"),
                               packet(A, "09:59:55", "trade", 103, receipt="10:00:01")])
        report = self.process()
        self.assertEqual((report["discarded"], report["coverage"]["conflict"]), (1, 1))
        self.assertEqual(report["batches"][0]["status"], "conflict")
        view = public_session(self.db, self.clock(), False)
        self.assertEqual(report["coverage"], view["coverage"])
        self.assertIsNone(view["rows"][0]["price"])


if __name__ == "__main__":
    unittest.main()
