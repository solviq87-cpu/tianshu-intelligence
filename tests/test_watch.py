"""Local-only, fictitious declaration and timed observations."""
from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_session import A, BATCH, packet
from tests.test_session_proof import proof_fixture
from tests.test_tracking import sample, tracking_fixture
from tianshu.archive import backup, save
from tianshu.facts import _canonical
from tianshu.positions import reentry_ready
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

    def policy(self):
        # Fictitious measurements only; production has no default time or band.
        return dict(version="private-reentry", evidence_ref="private-measurement",
                    measured_at=self.now.isoformat(), cooldown_seconds=4, hysteresis_cny=Decimal("2.00"))

    def revise(self, policy):
        change = self.change | dict(change_id="new", effective_at=self.now.isoformat(),
                                   known_at=self.now.isoformat(), watch=self.change["watch"] | {"reentry": policy})
        del change["position"]
        save_tracking(self.db, change, self.now)

    def test_low_open_is_visible_once_until_watch_removed_or_access_expires(self):
        warning = "实际撮合低于当日适用前收"
        joint = public_tracking(self.db, self.now, False)
        self.assertEqual(joint["intraday"]["rows"][0]["risks"].count(warning), 1)
        self.assertNotIn("watch_risks", joint["items"][0])

        db = self.db.with_name("watch.sqlite")
        run = sample(code=A[-6:], price=100)
        run["rows"][0]["name"] = self.change["name"]
        prior = datetime.fromisoformat(run["as_of"])
        save(db, run, prior)
        declaration = dict(self.change)
        del declaration["position"]
        save_tracking(db, declaration, prior)
        end = self.now + timedelta(milliseconds=120)
        ingest_session(db, self.snapshot, self.permit | {"valid_until": end.isoformat()}, self.now)
        result = public_tracking(db, self.now, False)
        item, = result["items"]
        self.assertEqual(result["refresh_after_ms"], 120)
        self.assertEqual(item["watch_risks"], [warning])
        self.assertEqual(item["watch_checked_at"], self.now.isoformat())
        self.assertNotIn("intraday", result)
        self.assertTrue(all(item[k] is None for k in ("position", "market_value", "pnl", "weight_pct")))
        restored = db.with_name("restored.sqlite")
        backup(db, restored)
        expired = public_tracking(restored, end, False)
        self.assertNotIn("watch_risks", expired["items"][0])
        self.assertNotIn("refresh_after_ms", expired)
        declaration.update(change_id="cancel", known_at=self.now.isoformat(),
                           watch=dict(active=False, above=None, below=None))
        save_tracking(db, declaration, self.now)
        self.assertEqual(public_tracking(db, self.now, False)["items"], [])

    def test_watch_follows_the_same_local_signal_from_pause_to_sector_withdrawal(self):
        from tests.test_session_signals import confirmed, history, pending, repeat
        from tianshu.archive import list_runs

        db = self.db.with_name("selection.sqlite")
        history(db)
        data, permit, now = confirmed()
        original = list_runs(db, now)[0]
        declaration = tracking_fixture(original)
        del declaration["position"]
        save_tracking(db, declaration, datetime.fromisoformat(original["as_of"]))
        ingest_session(db, data, permit, now)
        first, = pending(db, now)
        self.assertNotIn("watch_risks", public_tracking(db, now, False)["items"][0])
        for clock, state, change, warning in (
                ("10:00:01", "暂停待核", "暂停待核", "盘中信号暂停待核"),
                ("10:00:02", "待审核", "风险撤回", "盘中信号因风险撤回")):
            updated, later = repeat(data, clock)
            payload = updated["screen"]["payload"]
            if change == "暂停待核":
                payload.pop("confirmation")
            else:
                payload["confirmation"]["securities"][A]["sector_risk"]["blocked"] = True
            ingest_session(db, updated, permit, later)
            latest = pending(db, later)[0]
            self.assertEqual((latest["signal_id"], latest["state"], latest["change"]),
                             (first["signal_id"], state, change))
            item, = public_tracking(db, later, False)["items"]
            self.assertEqual(item["watch_risks"], [warning])
            self.assertEqual(item["price"], original["rows"][0]["price"])

    def test_unmeasured_chatter_and_batch_switch_do_not_rearm_one_direction(self):
        for price in (107, 108, 107, 108):
            self.step(price)
        self.assertEqual(len(self.alerts()), 1)
        for price in (107, 108):
            self.now += timedelta(seconds=1)
            current = tick(self.snapshot, self.now, price)
            self.snapshot, self.permit = json.loads(json.dumps([current, self.permit]).replace(BATCH, "next"))
            ingest_session(self.db, self.snapshot, self.permit, self.now)
        self.assertEqual(len(self.alerts()), 1)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM watch_ticks WHERE kind='suppressed_above'")
                             .fetchone()[0], 2)

    def test_measured_crossing_requires_cooldown_and_a_new_excursion_after_a_denial(self):
        self.revise(self.policy())
        # The first retreat reaches the band too soon. The second is too shallow.
        for price in (105, 108, 106, 108, 107, 108, 106, 107):
            self.step(price)
        self.assertEqual(len(self.alerts()), 1)
        restored = self.db.with_name("restore.sqlite")
        backup(self.db, restored)
        self.step(108)
        ingest_session(restored, self.snapshot, self.permit, self.now)
        self.assertEqual(self.alerts(), self.alerts(restored))
        for price in (100, 101, 100, 102, 100):
            self.step(price)
        alerts = self.alerts()
        self.assertEqual([a["kind"] for a in alerts], ["below", "below", "above", "above"])
        self.assertEqual(len({a["alert_id"] for a in alerts}), 4)
        self.assertNotIn("private-", json.dumps(public_tracking(self.db, self.now, False)))

    def test_conflict_clears_a_prior_reset_but_not_the_last_trigger(self):
        self.revise(self.policy())
        for price in (107, 108, 105):
            self.step(price)
        self.step(106, at=self.now)
        self.step(107)
        self.step(108)
        self.assertEqual(len(self.alerts()), 1)
        self.step(106)
        self.step(108)
        self.assertEqual(len(self.alerts()), 2)

    def test_delayed_receipts_cannot_shorten_either_clock(self):
        self.revise(self.policy())
        start = self.now
        self.step(107)
        self.now += timedelta(seconds=2)
        self.step(108, at=start + timedelta(seconds=2))  # first alert at local second 4
        self.step(106)
        self.step(108)  # 4 source seconds, only 2 local
        self.assertEqual(len(self.alerts()), 1)
        self.step(106)
        self.now += timedelta(seconds=1)
        self.step(108, at=start + timedelta(seconds=8))  # second alert at local second 9
        self.step(106)
        self.now += timedelta(seconds=2)
        self.step(108, at=start + timedelta(seconds=11))  # 4 local seconds, only 3 source
        self.assertEqual(len(self.alerts()), 2)

    def test_rule_validation_and_exact_currency_and_clock_boundaries(self):
        for bad in (None, dict(), self.policy() | {"hysteresis_cny": 0}, self.policy() | {"version": "未知"},
                    self.policy() | {"cooldown_seconds": True}, self.policy() | {"evidence_ref": " "},
                    self.policy() | {"measured_at": (self.now + timedelta(seconds=1)).isoformat()}):
            with self.subTest(policy=bad), self.assertRaises(ValueError):
                self.revise(bad)
        with localcontext() as ctx:
            ctx.prec = 4
            at = self.now + timedelta(seconds=4)
            self.assertTrue(reentry_ready(self.policy(), "above", 108, self.now, 106, at))
            self.assertFalse(reentry_ready(self.policy(), "above", 108, self.now, "106.000000000001", at))
            early = at - timedelta(microseconds=1)
            self.assertFalse(reentry_ready(self.policy(), "below", 100, self.now, 102, early))

    def test_existing_crossing_is_preserved_but_does_not_repeat_on_upgrade(self):
        # Emulate the previous quote-only serialization, including its original digest.
        with patch("tianshu.watch._canonical", side_effect=lambda data: _canonical(data["sample"])):
            self.step(107)
            self.step(108)
        self.step(107)
        self.step(108)
        self.assertEqual(len(self.alerts()), 1)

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

    def test_old_watch_cannot_cross_after_a_split_even_on_the_next_session(self):
        self.db = self.db.with_name("split-watch.sqlite")
        prior, current = (sample(day, price, code=A[-6:]) for day, price in ((-3, 200), (0, 100)))
        for run in (prior, current):
            run["rows"][0]["name"] = self.change["name"]
        earlier, at = (datetime.fromisoformat(r["as_of"]) for r in (prior, current))
        current["rows"][0].update(prior="100", adjustment=dict(previous_trade_date=prior["trade_date"],
                                                               factor="2", action="split"))
        save(self.db, prior, earlier)
        old = tracking_fixture(prior)
        old["watch"].update(above=108, below=100)
        save_tracking(self.db, old, earlier)
        save(self.db, current, at)
        ingest_session(self.db, self.snapshot, self.permit, self.now)
        self.step(100)
        self.assertFalse(self.alerts())
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT kind FROM watch_ticks ORDER BY rowid DESC LIMIT 1").fetchone(),
                             ("gap",))
        post = self.change | dict(change_id="renew", known_at=self.now.isoformat())
        del post["position"]
        save_tracking(self.db, post, self.now)
        self.step(103)
        self.step(100)
        restored = self.db.with_name("split-restored.sqlite")
        backup(self.db, restored)
        self.assertEqual([x["kind"] for x in self.alerts(restored)], ["below"])
        view = public_tracking(restored, self.now, False)
        self.assertIsNone(view["items"][0]["pnl"])
        self.assertFalse(view["intraday"]["complete"])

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
