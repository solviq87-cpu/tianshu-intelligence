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
