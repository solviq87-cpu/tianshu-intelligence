"""Local-only, fictitious declaration and timed observations."""
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.test_session import A, packet
from tests.test_session_proof import proof_fixture
from tests.test_tracking import sample, tracking_fixture
from tianshu.archive import backup, save
from tianshu.session_store import ingest_session
from tianshu.tracking import public_tracking, save_tracking


def tick(snapshot, now, price, *, at=None):
    at = at or now
    quote = packet(A, at.strftime("%H:%M:%S"), "trade", price, receipt=now.strftime("%H:%M:%S"))
    quote["source"] = "unit-quote"
    quote["payload"]["upstream"] = "unit-origin"
    return snapshot | dict(as_of=now.isoformat(), observations=snapshot["observations"] + [quote])


class WatchTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "local.sqlite"
        self.snapshot, self.permit, self.now = proof_fixture()
        run = sample(code=A[-6:], price=100)
        run["rows"][0]["name"] = self.permit["master"]["securities"][A]["name"]
        prior = datetime.fromisoformat(run["as_of"])
        save(self.db, run, prior)
        self.change = tracking_fixture(run)
        self.change.update(watch=dict(active=True, above=108, below=100))
        save_tracking(self.db, self.change, prior)
        ingest_session(self.db, self.snapshot, self.permit, self.now)

    def step(self, price, *, at=None):
        self.now += timedelta(seconds=1)
        self.snapshot = tick(self.snapshot, self.now, price, at=at)
        return ingest_session(self.db, self.snapshot, self.permit, self.now)

    def alerts(self, db=None):
        return [a for a in public_tracking(db or self.db, self.now, False)["alerts"] if a.get("intraday")]

    def test_replays_and_restart_retain_each_distinct_crossing_without_external_actions(self):
        self.assertEqual(self.alerts(), [])
        self.step(100)
        self.assertFalse(ingest_session(self.db, self.snapshot, self.permit, self.now))
        self.step(100)
        self.step(108)
        self.step(103, at=self.now - timedelta(seconds=5))  # older packet never replaces the latest
        self.step(98)
        original = self.alerts()
        self.assertEqual([(r["price"], r["kind"]) for r in original],
                         [("98", "below"), ("108", "above"), ("100", "below")])
        self.assertTrue(all(r["signal_id"] == self.change["signal_id"] for r in original))
        copy = self.db.with_name("restored.sqlite")
        backup(self.db, copy)
        self.assertEqual(self.alerts(copy), original)
        with closing(sqlite3.connect(copy)) as con, con:
            con.execute("UPDATE watch_ticks SET sample='null' WHERE kind='above'")
        with self.assertRaises(ValueError):
            backup(copy, copy.with_name("tampered.sqlite"))

    def test_atomic_failure_and_reset_after_conflict_clock_gap_and_unwatch(self):
        def stop(con):
            self.assertEqual(con.execute("SELECT count(*) FROM watch_ticks WHERE kind='below'").fetchone()[0], 1)
            raise ValueError("本机测试：中断")
        later = self.now + timedelta(seconds=1)
        with self.assertRaisesRegex(ValueError, "中断"):
            ingest_session(self.db, tick(self.snapshot, later, 100), self.permit, later, on_commit=stop)
        self.assertFalse(self.alerts())
        self.step(109)
        self.step(101, at=self.now)
        self.step(95)
        self.assertFalse(self.alerts())
        self.step(108)
        self.assertEqual(len(self.alerts()), 1)
        self.assertIsNone(public_tracking(self.db, self.now, False)["intraday"]["rows"][0]["sellable"])
        change = self.change | dict(change_id="cancel", effective_at=self.now.isoformat(),
            known_at=self.now.isoformat(), watch=dict(active=False, above=None, below=None))
        change.pop("position")
        save_tracking(self.db, change, self.now)
        self.step(98)
        self.assertEqual(len(self.alerts()), 1)

    def test_expired_clock_prevents_a_later_price_creating_an_alert(self):
        self.now += timedelta(minutes=6)
        self.step(98)
        self.assertEqual(self.alerts(), [])
        self.assertFalse(public_tracking(self.db, self.now, False)["intraday"]["rows"][0]["timely"])

    def test_watch_renewal_cannot_rebind_an_old_position_to_a_new_name(self):
        prior, current = (sample(day, 100, code=A[-6:]) for day in (-3, 0))
        current["rows"][0]["name"] = self.change["name"]
        at = datetime.fromisoformat(current["as_of"])

        def prepare(name):
            db = self.db.with_name(name)
            earlier = datetime.fromisoformat(prior["as_of"])
            save(db, prior, earlier)
            save_tracking(db, tracking_fixture(prior), earlier)
            save(db, current, at)
            return db

        # Matching the watch name alone cannot override a different closing name.
        db = prepare("rename.sqlite")
        self.permit["master"]["securities"][A]["name"] = prior["rows"][0]["name"]
        ingest_session(db, self.snapshot, self.permit, self.now)
        with closing(sqlite3.connect(db)) as con:
            self.assertFalse(con.execute("SELECT 1 FROM watch_ticks").fetchone())
        self.permit["master"]["securities"][A]["name"] = self.change["name"]
        # Use a distinct isolated database to exercise the matching quote case.
        db = prepare("watch-only.sqlite")
        change = self.change | {"change_id": "new-watch"}
        del change["position"]
        save_tracking(db, change, at)
        ingest_session(db, self.snapshot, self.permit, self.now)
        self.now += timedelta(seconds=1)
        ingest_session(db, tick(self.snapshot, self.now, 100), self.permit, self.now)
        self.assertEqual([a["kind"] for a in self.alerts(db)], ["below"])
        view = public_tracking(db, self.now, False)
        self.assertNotIn("unmatched_name", view["items"][0]["watch"])
        self.assertIsNone(view["items"][0]["market_value"])
        self.assertFalse(view["intraday"]["complete"])
        self.assertIn("名称", view["intraday"]["rows"][0]["status"])
