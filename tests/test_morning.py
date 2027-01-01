"""Isolated workbench reads across a mainland market closure."""
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.test_events import event_fixture, revision
from tests.test_review import with_next
from tests.test_session import A, DAY, live_batch, packet
from tianshu.archive import save
from tianshu.events import ingest_events
from tianshu.pipeline import analyze
from tianshu.session_store import ingest_session, session_reader


class MorningTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "archive.sqlite"
        data, ref, permit, self.close = with_next()
        data, ref, permit = json.loads(json.dumps([data, ref, permit]).replace("990099", "009999"))
        permit["valid_until"] = "2026-10-08T17:00:00+08:00"
        self.run = analyze(data, ref, self.close, permit)
        save(self.db, self.run, self.close)
        self.at = datetime.fromisoformat("2026-10-08T01:10:00+00:00")
        self.read = session_reader(self.db, False, lambda: self.at)

    def test_next_open_only_and_clock(self):
        cutoff = self.at
        for days in (7, 1):
            self.at = cutoff - timedelta(days=days)
            self.assertIsNone(self.read())
        self.at = cutoff - timedelta(seconds=1)
        pending = self.read()
        self.assertNotIn("morning", pending)
        self.assertEqual(pending["refresh_after_ms"], 1000)
        self.at = cutoff
        self.assertIsNone(session_reader(self.db, True, lambda: self.at)())
        plan = self.read()["morning"]
        self.assertEqual((plan["previous"], plan["day"]), ("2026-09-30", "2026-10-08"))
        self.assertTrue(plan["watch"][0]["candidate"])
        self.assertNotIn("private-", json.dumps(plan))
        self.at += timedelta(minutes=1)
        self.read()
        self.at = cutoff
        self.assertIn("回拨", self.read()["unavailable"])
        self.at = cutoff + timedelta(hours=6)
        self.assertIsNone(self.read())

    def test_holiday_revision_and_late_import(self):
        batch, permit = event_fixture(self.run)
        permit["valid_until"] = "2026-10-08T17:00:00+08:00"
        first, = batch["events"]
        now = self.close + timedelta(minutes=1)
        self.assertEqual(ingest_events(self.db, batch, permit, now), 1)
        self.assertEqual(ingest_events(self.db, batch, permit, now), 0)
        correction = revision(first, "second", "correct", "catalyst", "合成更正")
        ingest_events(self.db, batch | dict(events=[correction]), permit, now + timedelta(days=1))
        plan = self.read()["morning"]
        item, = plan["events"]
        self.assertEqual(item["title"], "合成更正")
        self.assertNotEqual(item["published_at"], item["known_at"])
        self.assertTrue(plan["watch"][0]["hold"])
        release = revision(correction, "third", "resolve", "resolved", "合成解除")
        self.at += timedelta(minutes=1)
        ingest_events(self.db, batch | dict(events=[release]), permit, self.at)
        for read in (self.read, session_reader(self.db, False, lambda: self.at)):
            after = read()["morning"]
            self.assertEqual(after["events"], plan["events"])
            self.assertEqual(after["watch"][0]["hold"], plan["watch"][0]["hold"])
            self.assertIsNone(after["watch"][0]["current_hold"])

    def test_today_tape_keeps_prior_plan(self):
        before = self.read()["morning"]
        data, permit, _ = live_batch("morning", "10:00:00", packet(A, "09:25:00", "matched", 99),
                                     packet(A, "09:59:50", "trade", 101))
        entity = before["watch"][0]["entity_id"]
        data, permit = json.loads(json.dumps([data, permit], ensure_ascii=False).replace(
            DAY, before["day"]).replace(A, entity).replace("合成甲", "合成测试股").replace("合成板块", "测试板块"))
        permit["master"]["securities"][entity]["reference_close_cny"] = 102
        for p in data["observations"]:
            p["payload"]["reference_close_cny"] = 102
        self.at = datetime.fromisoformat(data["as_of"])
        ingest_session(self.db, data, permit, self.at)
        view = self.read()
        watch, = view["morning"]["watch"]
        self.assertTrue(watch["aligned"])
        self.assertEqual(watch["plan"], before["watch"][0]["plan"])
        row = next(r for r in view["rows"] if r["entity_id"] == entity)
        self.assertEqual(row["auction"]["matched"]["price"], "99")
        self.assertEqual(row["price"], "101")
        self.assertFalse(view["formal"])

    def test_new_year_needs_next_open_and_active_grant(self):
        data, ref, permit, _ = with_next()
        data["market"]["next_session"]["payload"]["calendar"] = [
            dict(trade_date=f"2027-01-{n:02d}", is_open=n == 4) for n in range(1, 5)]
        data, ref, permit = json.loads(json.dumps([data, ref, permit]).replace(
            "2026-09-30", "2026-12-31").replace("2026-10-08", "2027-01-04"))
        permit["valid_until"] = "2027-01-04T09:11:00+08:00"
        now = datetime.fromisoformat(ref["as_of"])
        save(self.db, analyze(data, ref, now, permit), now)
        for day in range(1, 4):
            self.at = datetime.fromisoformat(f"2027-01-{day:02d}T09:10:00+08:00")
            self.assertIsNone(self.read())
        self.at += timedelta(days=1)
        self.assertEqual(self.read()["morning"]["previous"], "2026-12-31")
        self.at += timedelta(minutes=1)
        self.assertIsNone(self.read())
