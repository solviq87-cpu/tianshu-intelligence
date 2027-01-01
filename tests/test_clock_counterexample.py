from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import secrets
import unittest

from tianshu import owner


class ClockCounterexampleTests(unittest.TestCase):
    def test_recent_session_rejects_pre_issue_clock(self):
        with TemporaryDirectory() as directory:
            db = Path(directory) / "local.sqlite"
            db.touch(mode=0o600)
            issued = datetime(2026, 7, 8, 12, tzinfo=timezone.utc)
            password = secrets.token_urlsafe(24)
            owner.initialize(db, password, issued)
            code = owner.pairing_code(db, password, "test device", issued)
            session = owner.pair(db, code, issued)
            with self.assertRaises(ValueError):
                owner.authenticate(db, session, issued - timedelta(seconds=2))
            self.assertTrue(owner.authenticate(db, session, issued))

class ClockHTTPTests(unittest.TestCase):
    def test_future_session_is_rejected_by_http(self):
        import test_workbench as wb
        fixture = wb.WorkbenchTests("runTest")
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        with fixture.serve(fixture.db) as port:
            valid_session = fixture.test_session
            fixture.request(port)
            future = datetime.now(timezone.utc) + timedelta(minutes=5)
            code = owner.pairing_code(fixture.db, fixture.test_password, "clock test", future)
            fixture.test_session = owner.pair(fixture.db, code, future)
            fixture.request(port, expected=401)
            fixture.test_session = valid_session
            fixture.request(port)

class ArchiveClockTests(unittest.TestCase):
    def test_rollback_during_ingest_is_rejected(self):
        import json
        from unittest.mock import patch
        from tests.test_rotation import combined_fixture
        import tianshu.__main__ as app

        data, ref, permit = combined_fixture()
        base = datetime.now(timezone.utc)
        permit["valid_until"] = (base + timedelta(hours=1)).isoformat()
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            paths = []
            for name, obj in zip(("snapshot", "reference", "permit"), (data, ref, permit)):
                path = folder / (name + ".json")
                path.write_text(json.dumps(obj), encoding="utf-8")
                paths.append(path)
            with patch.object(app, "datetime") as clock:
                clock.now.return_value = base
                app.ingest(folder / "stable.sqlite", *paths)
            with patch.object(app, "datetime") as clock:
                clock.now.side_effect = [base, base + timedelta(seconds=2), base]
                with self.assertRaisesRegex(ValueError, "时钟回拨"):
                    app.ingest(folder / "rollback.sqlite", *paths)
