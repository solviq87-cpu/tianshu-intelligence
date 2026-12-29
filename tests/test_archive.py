"""Synthetic archive checks. No external provider or notification channel."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tianshu.archive import backup, list_runs, save


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "archive.sqlite"
        self.now = datetime.fromisoformat("2020-01-02T15:05:00+08:00")
        self.end = self.now + timedelta(minutes=10)
        self.run_data = {
            "batch_id": "sample", "trade_date": "2020-01-02", "mode": "daily",
            "source": "synthetic-test", "as_of": self.now.isoformat(),
            "expires_at": self.end.isoformat(),
            "rows": [
                {"entity_id": f"SZ:stock:{i:06d}", "signal_id": f"test-{i}",
                 "status": status, "evidence": {"price": 10 + i, "reasons": ["合成"]}}
                for i, status in enumerate(("eligible", "observe", "blocked", "no_match"))
            ],
        }

    def test_frozen_evidence_and_review_expiry(self):
        original = deepcopy(self.run_data)
        save(self.db, self.run_data, self.now)
        save(self.db, dict(reversed(list(self.run_data.items()))), self.now)
        self.assertEqual(original, self.run_data)
        self.run_data["rows"][0]["evidence"]["price"] = 999
        with self.assertRaises(ValueError):
            save(self.db, self.run_data, self.now)
        stored, = list_runs(self.db, self.now)
        self.assertEqual([row.pop("notification") for row in stored["rows"]],
                         ["待审核", "不发送", "不发送", "不发送"])
        self.assertEqual(stored, original)
        self.assertEqual(list_runs(self.db, self.end)[0]["rows"][0]["notification"], "已过期")
        save(self.db, original, self.now)
        self.assertEqual(list_runs(self.db, self.now)[0]["rows"][0]["notification"], "已过期")

    def test_only_daily_can_queue_and_late_import_is_expired(self):
        for mode in ("synthetic", "historical"):
            save(self.db, self.run_data | {"mode": mode}, self.now)
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM reviews").fetchone(), (0,))
        save(self.db, self.run_data, self.end)
        states = {r["mode"]: r["rows"][0]["notification"] for r in list_runs(self.db, self.end)}
        self.assertEqual(states, {"synthetic": "不发送", "historical": "不发送", "daily": "已过期"})

    def test_same_window_or_signal_collision_rolls_back_all_rows(self):
        save(self.db, self.run_data, self.now)
        before = list_runs(self.db, self.now)
        first = {"entity_id": "SH:stock:000000", "signal_id": "new", "status": "eligible"}
        for conflict in ({"entity_id": "SZ:stock:000000"}, {"signal_id": "test-0"}):
            second = first | {"entity_id": "SH:stock:000001", "signal_id": "other"} | conflict
            run = self.run_data | {"batch_id": "new", "rows": [first, second]}
            with self.subTest(conflict=conflict), self.assertRaises(ValueError):
                save(self.db, run, self.now)
            self.assertEqual(list_runs(self.db, self.now), before)
        save(self.db, self.run_data | {"batch_id": "new", "rows": [first]}, self.now)
        self.assertEqual(len(list_runs(self.db, self.now)), 2)

    def test_rejected_batch_does_not_roll_back_a_preexisting_expiry(self):
        save(self.db, self.run_data, self.now)
        first = {"entity_id": "SH:stock:000000", "signal_id": "new", "status": "eligible"}
        other = first | {"entity_id": "SZ:stock:000001", "signal_id": "test-0"}
        with self.assertRaisesRegex(ValueError, "整批未写入"):
            save(self.db, self.run_data | {"batch_id": "failed", "rows": [first, other]}, self.end)
        original, = list_runs(self.db, self.now)
        self.assertEqual((original["batch_id"], original["rows"][0]["notification"]), ("sample", "已过期"))
        with closing(sqlite3.connect(self.db)) as con:
            self.assertIsNone(con.execute("SELECT 1 FROM signals WHERE signal_id='new'").fetchone())

    def test_late_arrival_never_replaces_current(self):
        save(self.db, self.run_data, self.now)
        old = self.run_data | {"batch_id": "late", "as_of": "2020-01-02T16:00:00+09:00",
                               "rows": [{"entity_id": "SH:stock:000001", "status": "no_match",
                                         "signal_id": "late"}]}
        save(self.db, old, self.now)
        self.assertEqual([r["batch_id"] for r in list_runs(self.db, self.now)], ["sample", "late"])

    def test_invalid_run_is_not_archived(self):
        for patch in [{"mode": "unknown"}, {"expires_at": "2020-01-02T16:00:00"},
                      {"as_of": self.end.isoformat()}, {"rows": [{"status": "eligible"}]},
                      {"rows": [self.run_data["rows"][0]] * 2}]:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                save(self.db, self.run_data | patch, self.now)
            self.assertEqual(list_runs(self.db, self.now), [])

    def test_verified_backup_and_restore_to_new_path(self):
        copy = self.db.with_name("copy.sqlite")
        restored = self.db.with_name("restored.sqlite")
        with self.assertRaises(ValueError):
            backup(self.db, copy)
        self.assertFalse(copy.exists())
        self.assertFalse(self.db.exists())
        save(self.db, self.run_data, self.now)
        expected = list_runs(self.db, self.now)
        backup(self.db, copy)
        save(self.db, self.run_data | {"mode": "synthetic"}, self.now)
        with self.assertRaises(ValueError):
            backup(self.db, copy)
        backup(copy, restored)
        self.assertEqual(list_runs(restored, self.now), expected)
        self.assertEqual(list_runs(restored, self.end)[0]["rows"][0]["notification"], "已过期")
        self.assertEqual(len(list_runs(self.db, self.end)), 2)

    def test_sqlite_integrity_alone_cannot_certify_a_recoverable_archive(self):
        for index, statement in enumerate((
            "DELETE FROM reviews",
            "UPDATE reviews SET expires_at='2030-01-02T12:05:00.000000+00:00'",
            "UPDATE reviews SET signal=(SELECT id FROM signals WHERE signal_id='test-1')",
            "UPDATE signals SET entity_id='SH:stock:990000' WHERE signal_id='test-2'",
            "DELETE FROM signals WHERE signal_id='test-3'",
            "UPDATE runs SET frozen='{broken'",
            "UPDATE runs SET batch_id='different'",
        )):
            with self.subTest(statement=statement):
                db = self.db.with_name(f"damaged-{index}.sqlite")
                copy = self.db.with_name(f"copy-{index}.sqlite")
                save(db, self.run_data, self.now)
                with closing(sqlite3.connect(db)) as con, con:
                    con.execute(statement)
                    self.assertEqual(con.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    self.assertIsNone(con.execute("PRAGMA foreign_key_check").fetchone())
                with self.assertRaises(ValueError):
                    backup(db, copy)
                self.assertFalse(copy.exists())
                with self.assertRaises(ValueError):
                    list_runs(db, self.end)
                with self.assertRaises(ValueError):
                    save(db, self.run_data, self.now)


if __name__ == "__main__":
    unittest.main()
