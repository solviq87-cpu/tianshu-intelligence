"""Fictitious manual changes and prices, isolated from any real account."""

from contextlib import closing
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tianshu.archive import _transaction, backup, list_runs, save
from tianshu.tracking import check_tracking, public_tracking, record_tracking, save_tracking
from tools.verify_daily import CHINA


def tracking_fixture(run):
    """One synthetic declaration bound to the first frozen signal."""
    row = run["rows"][0]
    at = datetime.fromisoformat(run["as_of"])
    return dict(mode=run["mode"], signal_id=row["signal_id"], entity_id=row["entity_id"],
                name=row["name"], change_id="manual-1", confirmed=True,
                effective_at=at.isoformat(), known_at=at.isoformat(),
                watch=dict(active=True, above=12, below=9),
                position=dict(cost=8, quantity=100, sellable=0, status="held"))


def sample(offset=0, price=10, status="eligible", mode="daily", code="990001"):
    stamp = datetime(2026, 7, 6, 15, 5, tzinfo=CHINA) + timedelta(days=offset)
    signal = f"{mode}-{offset}-{code}"
    row = dict(entity_id="SH:stock:" + code, name="合成测试股", signal_id=signal,
               price=str(price), source_time=stamp.isoformat(), status=status)
    return dict(mode=mode, trade_date=stamp.date().isoformat(), batch_id=signal, as_of=stamp.isoformat(),
                expires_at=(stamp + timedelta(hours=1)).isoformat(), rows=[row])


class TrackingTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "holdings.sqlite"
        self.run = sample()
        self.now = datetime.fromisoformat(self.run["as_of"])
        save(self.db, self.run, self.now)
        self.change = tracking_fixture(self.run)

    def update(self, **patch):
        self.now += timedelta(minutes=1)
        data = {k: v for k, v in self.change.items() if k not in ("watch", "position")}
        data.update(change_id=self.now.isoformat(), known_at=self.now.isoformat())
        return save_tracking(self.db, data | patch, self.now)

    def view(self):
        return public_tracking(self.db, self.now, False)

    def test_split_requires_separate_confirmations_of_position_and_watch(self):
        from tests.test_study import add_adjustment, study_fixture
        from tianshu.chart_evidence import _chain
        from tianshu.pipeline import analyze

        db = self.db.with_name("split.sqlite")
        chain = []
        for n, (data, ref, permit) in enumerate(study_fixture()[0]):
            data["mode"] = permit["mode"] = "daily"
            now = datetime.fromisoformat(ref["as_of"])
            entity = data["evidence"][0]["entity_id"]
            if n:
                data["observations"][0]["payload"].update(reference_close_cny=50, close_cny_unadjusted=50)
                ref["reference_closes"][entity] = ref["closes"][entity] = 50
            add_adjustment(data, ref, permit, ("2019-12-31", "2020-01-02", "2020-01-03")[n],
                           factor=2 if n else 1, action="split" if n == 1 else "none")
            run = analyze(data, ref, now, permit, db=db)
            save(db, run, now)
            chain.append((run, run["rows"][0]))
            if not n:
                initial = tracking_fixture(run)
                initial["watch"].update(above=110, below=90)
                initial["position"]["cost"] = 100
                save_tracking(db, initial, now)
                continue
            self.assertIsNone(_chain(chain))
            result = public_tracking(db, now, False)
            item, = result["items"]
            self.assertEqual(item["price"], "50")
            for field in ("pnl", "pnl_pct", "market_value", "weight_pct"):
                self.assertIsNone(item[field], field)
            for part in ("watch", "position"):
                self.assertEqual(item[part]["basis_change"], "2020-01-03")
            self.assertNotIn("below", [a["kind"] for a in result["alerts"]])
        with closing(sqlite3.connect(db)) as con:
            self.assertFalse(con.execute("SELECT * FROM tracking_alerts WHERE kind='below'").fetchall())
        # A legacy local alert is still checked and archived, but no longer shown.
        with _transaction(db, now) as (con, _):
            con.execute("INSERT INTO tracking_alerts VALUES(?,?,?,?,?,?)", (
                "daily", chain[1][1]["signal_id"], chain[0][1]["signal_id"], "below",
                initial["change_id"], chain[1][0]["as_of"]))
        restored = self.db.with_name("split-backup.sqlite")
        backup(db, restored)
        post = tracking_fixture(run)
        post.pop("watch")
        post["position"].update(quantity=200, cost=50)
        for i, updates in enumerate(({"effective_at": initial["effective_at"]},
                                     {"signal_id": initial["signal_id"]}, {})):
            now += timedelta(seconds=1)
            save_tracking(restored, post | updates | dict(change_id=f"post-{i}", known_at=now.isoformat()), now)
            result = public_tracking(restored, now, False)
            item, = result["items"]
            self.assertEqual(item["watch"]["basis_change"], "2020-01-03")
            self.assertNotIn("below", [a["kind"] for a in result["alerts"]])
            if updates:
                self.assertIsNone(item["market_value"])
        self.assertEqual((item["market_value"], item["weight_pct"], item["pnl"]), ("10000", "100.00", "0"))
        post.pop("position")
        save_tracking(restored, post | dict(change_id="post-watch", watch=dict(active=True, above=55, below=45)), now)
        self.assertNotIn("basis_change", public_tracking(restored, now, False)["items"][0]["watch"])

    def test_crossings_remain_unique_and_bound_to_original_signal(self):
        self.assertEqual(save_tracking(self.db, self.change, self.now), 1)
        self.assertEqual(save_tracking(self.db, self.change, self.now), 0)
        for day, price in ((1, 12), (2, 13), (3, 8)):
            run = sample(day, price, "blocked")
            self.now = datetime.fromisoformat(run["as_of"])
            save(self.db, run, self.now)
            save(self.db, run, self.now)
            with _transaction(self.db, self.now) as (con, _):
                record_tracking(con, run, self.now)
                record_tracking(con, run, self.now)
        result = self.view()
        item, = result["items"]
        self.assertEqual((item["price"], item["status"], item["pnl"]), ("8", "blocked", "0"))
        self.assertCountEqual([a["kind"] for a in result["alerts"]], ["above", "below", "status", "expired"])
        self.assertEqual(result, self.view())
        self.assertEqual(len(list_runs(self.db, self.now)), 4)
        copied = self.db.with_name("restored.sqlite")
        backup(self.db, copied)
        self.assertEqual(result, public_tracking(copied, self.now, False))
        with closing(sqlite3.connect(copied)) as con:
            con.execute("UPDATE tracking_alerts SET previous_id=signal_id WHERE kind='above'")
            with self.assertRaises(ValueError):
                check_tracking(con)

    def test_position_and_watch_are_independent_and_history_is_isolated(self):
        save_tracking(self.db, self.change, self.now)
        self.update(watch=dict(active=False, above=None, below=None))
        item, = self.view()["items"]
        self.assertIsNone(item["watch"])
        self.assertEqual((item["market_value"], item["pnl"], item["pnl_pct"], item["position"]["sellable"]),
                         ("1000", "200", "25.00", 0))
        for mode in ("historical", "synthetic"):
            run = sample(mode=mode, price=99)
            save(self.db, run, self.now)
            declaration = tracking_fixture(run)
            if mode == "synthetic":
                with self.assertRaises(ValueError):
                    save_tracking(self.db, declaration, self.now)
            save_tracking(self.db, declaration, self.now, demo=mode == "synthetic")
        self.assertEqual({i["mode"] for i in self.view()["items"]}, {"daily", "historical"})
        demo, = public_tracking(self.db, self.now, True)["items"]
        self.assertEqual(demo["mode"], "synthetic")
        self.update(position=dict(status="closed", quantity=0, sellable=0, cost=None))
        self.assertEqual([i["mode"] for i in self.view()["items"]], ["historical"])

    def test_cancelled_watch_not_restored_by_original_joint_holding(self):
        save_tracking(self.db, self.change, self.now)
        self.update(watch=dict(active=False, above=None, below=None))
        later = sample(1, 12)
        self.now = datetime.fromisoformat(later["as_of"])
        save(self.db, later, self.now)
        with _transaction(self.db, self.now) as (con, stamp):
            self.assertFalse(con.execute("SELECT 1 FROM tracking_alerts WHERE kind='above'").fetchone())
            con.execute("INSERT INTO tracking_alerts VALUES(?,?,?,?,?,?)", (
                "daily", later["rows"][0]["signal_id"], self.change["signal_id"], "above", "manual-1", stamp))
        self.assertFalse(any(a["kind"] == "above" for a in self.view()["alerts"]))
        self.assertEqual(self.view()["items"][0]["market_value"], "1200")

    def test_only_complete_same_day_values_have_a_weight(self):
        save_tracking(self.db, self.change, self.now)
        other = sample(code="990002", price="30.00")
        save(self.db, other, self.now)
        change = tracking_fixture(other) | {"change_id": "other"}
        change["position"].update(cost=None, sellable=None)
        save_tracking(self.db, change, self.now)
        items = {item["entity_id"]: item for item in self.view()["items"]}
        self.assertEqual(items[self.change["entity_id"]]["weight_pct"], "25.00")
        second = items[change["entity_id"]]
        self.assertEqual((second["weight_pct"], second["market_value"]), ("75.00", "3000.00"))
        self.assertIsNone(second["pnl"])
        self.assertIsNone(second["position"]["sellable"])
        self.update(position=dict(status="unknown", quantity=None, sellable=None, cost=None))
        self.assertTrue(all(r["weight_pct"] is None for r in self.view()["items"]))
        self.update(position=dict(status="held", quantity=100, sellable=10, cost=Decimal("10.01")))
        next_day = sample(1)
        self.now = datetime.fromisoformat(next_day["as_of"])
        save(self.db, next_day, self.now)
        self.assertTrue(all(r["weight_pct"] is None for r in self.view()["items"]))
        self.assertEqual(self.view()["items"][0]["pnl"], "-1.00")

    def test_linked_events_and_private_identity(self):
        from tests.test_events import event_fixture, revision
        from tests.test_workbench import fixture
        from tianshu.pipeline import analyze
        from tianshu.events import ingest_events

        db = self.db.with_name("events.sqlite")
        data, ref, permit = fixture("daily", day="2026-07-06")
        now = datetime.fromisoformat(ref["as_of"])
        run = analyze(data, ref, now, permit)
        save(db, run, now)
        item = tracking_fixture(run)
        item.pop("signal_id")
        item["trade_date"] = run["trade_date"]
        save_tracking(db, item, now)
        batch, grant = event_fixture(run)
        now += timedelta(seconds=10)
        ingest_events(db, batch, grant, now)
        before = public_tracking(db, now, False)
        self.assertEqual(before["items"][0]["hold"], "block")
        self.assertEqual([a["kind"] for a in before["alerts"]], ["event"])
        revoke = revision(batch["events"][0], "clear", "resolve", "resolved", "新公告明确解除")
        now += timedelta(minutes=2)
        ingest_events(db, batch | {"events": [revoke]}, grant, now)
        after = public_tracking(db, now, False)
        self.assertIsNone(after["items"][0]["hold"])
        self.assertEqual(len(after["alerts"]), 2)
        self.assertEqual(after["items"][0]["price"], run["rows"][0]["price"])
        self.assertEqual(after["items"][0]["pnl"], "9400")

    def test_name_conflict_preserves_declarations_but_not_valuation_or_stale_alerts(self):
        save_tracking(self.db, self.change, self.now)
        renamed, other = sample(1, 12), sample(1, 15, code="990002")
        renamed["rows"][0]["name"] = "合成新名"
        self.now = datetime.fromisoformat(renamed["as_of"])
        save(self.db, renamed, self.now)
        save(self.db, other, self.now)
        save_tracking(self.db, tracking_fixture(other) | {"change_id": "other"}, self.now)
        row = renamed["rows"][0]
        items = {r["entity_id"]: r for r in self.view()["items"]}
        item = items[row["entity_id"]]
        self.assertEqual((item["name"], item["price"]), ("合成新名", "12"))
        self.assertEqual(item["watch"]["unmatched_name"], self.change["name"])
        self.assertEqual(item["position"]["unmatched_name"], self.change["name"])
        self.assertIsNone(item["market_value"])
        self.assertIsNone(item["pnl"])
        self.assertTrue(all(r["weight_pct"] is None for r in items.values()))
        with _transaction(self.db, self.now) as (con, now):
            self.assertFalse(con.execute("SELECT 1 FROM tracking_alerts").fetchone())
            # A pre-fix archive may contain a structurally valid crossing for
            # the other name. It must remain verifiable without being shown.
            con.execute("INSERT INTO tracking_alerts VALUES(?,?,?,?,?,?)",
                        ("daily", row["signal_id"], self.change["signal_id"], "above", "manual-1", now))
        copy = self.db.with_name("before.sqlite")
        backup(self.db, copy)
        self.assertFalse(any(a["kind"] == "above" for a in public_tracking(copy, self.now, False)["alerts"]))
        renewed = tracking_fixture(renamed) | {"change_id": "new-position"}
        del renewed["watch"]
        save_tracking(self.db, renewed, self.now)
        item = next(r for r in self.view()["items"] if r["entity_id"] == row["entity_id"])
        self.assertEqual(item["watch"]["unmatched_name"], self.change["name"])
        self.assertEqual((item["market_value"], item["weight_pct"]), ("1200", "44.44"))
        later = sample(2, 8)
        later["rows"][0]["name"] = row["name"]
        self.now = datetime.fromisoformat(later["as_of"])
        save(self.db, later, self.now)
        self.assertFalse(any(a["kind"] in ("above", "below") for a in self.view()["alerts"]))

    def test_unauthorized_conflicting_and_future_declarations_fail(self):
        future = (self.now + timedelta(seconds=1)).isoformat()
        pos = self.change["position"]
        for patch in ({"confirmed": False}, {"entity_id": "SZ:stock:990001"}, {"name": "其他测试股"},
                      {"known_at": future}, {"effective_at": future}, {"account": "not-allowed"},
                      {"mode": "historical"}, {"position": pos | {"sellable": 101}},
                      {"position": pos | {"quantity": True}}, {"position": pos | {"cost": -1}},
                      {"watch": dict(active=True, above=1, below=1)}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                save_tracking(self.db, self.change | patch, self.now)
        self.assertFalse(self.view()["items"])
        save_tracking(self.db, self.change, self.now)
        with self.assertRaises(ValueError):
            save_tracking(self.db, self.change | {"position": pos | {"quantity": 200}}, self.now)
        earlier = self.now - timedelta(seconds=1)
        self.assertFalse(public_tracking(self.db, earlier, False)["items"])
