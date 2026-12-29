"""Isolated, fabricated inputs for local archive and measurement contracts."""

from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from tianshu.archive import backup, list_runs, save
from tianshu.operations import (batch_guard, capacity, distribution, operations_status, service,
                                record_timings, verify_archive, writer)
from tianshu.session import analyze_session
from tianshu.session_store import ingest_session
from tests.test_session import A, B, C, packet, session_fixture, ts


class LocalOperations(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "private.sqlite"
        self.data, self.permit, self.now = session_fixture()
        self.run = dict(mode="synthetic", trade_date=self.data["trade_date"], batch_id="secret-batch",
                        as_of=self.now.isoformat(), expires_at=(self.now + timedelta(hours=1)).isoformat(),
                        rows=[dict(entity_id=A, signal_id="private-number", status="eligible")])

    def test_interruption_and_restart_use_native_commit_as_completion(self):
        # Process death leaves no Python finally block to release the lock.
        program = """
from datetime import datetime
import json, os, sys
from tianshu.operations import batch_guard
data = json.loads(sys.argv[2])
with batch_guard(sys.argv[1], "run", data, datetime.fromisoformat(data["as_of"])):
    os._exit(9)
"""
        result = subprocess.run([sys.executable, "-B", "-c", program, str(self.db), json.dumps(self.run)],
                                cwd=Path(__file__).resolve().parents[1])
        self.assertEqual(result.returncode, 9)
        report = operations_status(self.db, demo=True)
        self.assertEqual(report["batches"]["unfinished"], 1)
        gap, = report["batches"]["pending"]
        self.assertEqual(gap["trade_date"], self.run["trade_date"])
        self.assertNotIn("secret-batch", json.dumps(report))
        with self.assertRaises(KeyboardInterrupt):
            with batch_guard(self.db, "run", self.run, self.now) as state:
                self.assertEqual(state, "resume")
                with self.assertRaises(ValueError), writer(self.db):
                    self.fail("second writer entered")
                save(self.db, self.run, self.now)
                raise KeyboardInterrupt  # Interruption after commit cannot reopen a job.
        with batch_guard(self.db, "run", self.run, self.now) as state:
            self.assertEqual(state, "complete")
        progress = operations_status(self.db, demo=True)["batches"]
        self.assertEqual((progress["unfinished"], progress["completed"], progress["resumed"]), (0, 1, 1))
        with self.assertRaises(ValueError), batch_guard(self.db, "run", self.run | {"extra": 1}, self.now):
            self.fail("changed original accepted")
        self.assertEqual(len(list_runs(self.db, self.now)), 1)

    def test_session_renewal_backup_restore_and_callback(self):
        for stamp in ("09:59:58", "10:00:00"):
            data, permit, now = session_fixture(stamp)
            with batch_guard(self.db, "session", data, now, permit=permit) as state:
                self.assertEqual(state, "new")
                ingest_session(self.db, data, permit, now, demo=True)
        with batch_guard(self.db, "session", data, now, permit=permit) as state:
            self.assertEqual(state, "complete")
        self.assertEqual(operations_status(self.db, demo=True)["batches"]["completed"], 2)
        record_timings(self.db, {"session": [7.5]}, self.now, demo=True)
        replica, restored = self.db.with_name("copy.sqlite"), self.db.with_name("restored.sqlite")
        backup(self.db, replica)
        backup(replica, restored)
        checks = []
        proof = verify_archive(restored, checks=[lambda con: checks.append(con.in_transaction)])
        self.assertEqual(proof, {"runs": 0, "captures": 2})
        self.assertEqual(checks, [True])
        with closing(sqlite3.connect(restored)) as con, con:
            con.execute("UPDATE operation_timings SET stage='unknown'")
        with self.assertRaises(ValueError):
            verify_archive(restored)
        self.assertEqual(verify_archive(self.db), proof)

    def test_no_space_and_failed_work_never_publish_a_batch(self):
        self.assertIsNone(capacity(self.db)["enough"])
        with self.assertRaises(ValueError), batch_guard(self.db, "run", self.run, self.now, required_bytes=2**64):
            self.fail("capacity gate bypassed")
        self.assertFalse(self.db.exists())
        with self.assertRaises(ValueError), batch_guard(self.db, "run", self.run, self.now):
            pass
        self.assertEqual(list_runs(self.db, self.now), [])
        self.assertEqual(operations_status(self.db, demo=True)["batches"]["unfinished"], 1)

    def test_service_singleton_is_independent_of_batch_writes_and_migration_is_atomic(self):
        with service(self.db), writer(self.db):
            with self.assertRaises(ValueError), service(self.db):
                self.fail("second service entered")
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("CREATE TABLE identity(owner TEXT)")
        before = self.db.read_bytes()
        with self.assertRaises(ValueError):
            list_runs(self.db, self.now)
        self.assertEqual(before, self.db.read_bytes())
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("DROP TABLE identity")
            con.execute("PRAGMA user_version=99")
        before = self.db.read_bytes()
        with self.assertRaises(ValueError):
            save(self.db, self.run, self.now)
        self.assertEqual(before, self.db.read_bytes())

    def test_private_measurements_quantiles_and_isolation(self):
        self.assertEqual(distribution(range(1, 21))["p95_ms"], 19)
        record_timings(self.db, {"read": [10, 25, 1000]}, self.now)
        record_timings(self.db, {"read": [99]}, self.now, demo=True)
        res = operations_status(self.db, samples={"read": [1001]}, clock_offsets_ms=[-5, 1])
        self.assertEqual(res["stages"]["read"], {"count": 4, "p50_ms": 25, "p95_ms": 1001,
                                                 "max_ms": 1001, "over_1s_ratio": 0.25})
        self.assertEqual(res["stages"]["clock_offset"]["max_ms"], 5)
        self.assertIsNone(res["stages"]["first_paint"]["over_1s_ratio"])
        self.assertIsNone(res["coverage"]["failed"])
        for invalid in ({"read": [True]}, {"read": [-1]}, {"read": [float("nan")]}, {"private-name": [1]}):
            with self.assertRaises(ValueError):
                record_timings(self.db, invalid, self.now)
        self.assertNotIn(str(self.db), json.dumps(res))

    def test_receipts_use_only_verified_rows_and_cannot_claim_a_full_market(self):
        failure = dict(schema_version=0, source="synthetic-quote", source_time=None, received_time=ts("09:59:59"),
                       entity_id=C, quality="error", payload=None)
        self.data["observations"].extend([packet(A, "09:59:44", "trade", 108, receipt="09:59:45"),
                                           failure, failure])
        view = analyze_session(self.data, self.permit, self.now)
        res = operations_status(self.db, demo=True, session=view, market_entities={A, B, C})
        self.assertEqual(res["stages"]["focus_interval"]["p50_ms"], 6000)
        self.assertIsNone(res["stages"]["clock_offset"]["p95_ms"])
        self.assertEqual(res["coverage"]["failed"], 1)
        self.assertEqual(res["coverage"]["focus_received"], 2)
        self.assertIsNone(res["coverage"]["market_covered_10m"])
        for private in (A, B, C, "private-permit", "secret-batch", "synthetic-quote"):
            self.assertNotIn(private, json.dumps(res))
        with self.assertRaises(ValueError):
            operations_status(self.db, session=view)

    def test_last_window_requires_an_independent_matching_universe(self):
        # Structural clock test only. No real market or provider is contacted.
        self.data["observations"].append(packet(C, "09:50:00", "trade", 102))
        view = analyze_session(self.data, self.permit, self.now)
        view["mode"] = "intraday"
        def covered(entities):
            return operations_status(self.db, session=view, market_entities=entities)["coverage"]["market_covered_10m"]
        self.assertIsNone(covered(None))
        self.assertTrue(covered({A, B, C}))
        self.assertFalse(covered({A, B, "other"}))
        view["checked_at"] = ts("10:00:00.000001")
        self.assertFalse(covered({A, B, C}))
