"""Exercise the actual loopback service with disposable identities and no remote calls."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
import secrets
import unittest

from tests import test_workbench as workbench
from tests.test_events import event_fixture
from tests.test_refresh import seed
from tests.test_tracking import sample, tracking_fixture
from tianshu.archive import save
from tianshu.events import ingest_events
from tianshu.pipeline import analyze
from tianshu.session_store import ingest_session, public_session
from tianshu.tracking import save_tracking
from tianshu.web import _heads, public_runs
from tianshu import owner


class AccessTests(unittest.TestCase):
    def setUp(self):
        self.case = workbench.WorkbenchTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.case.ingest(*workbench.fixture())

    def test_private_service_requires_binding_and_no_redirected_enrollment(self):
        self.case.cli("serve", "--db", self.case.db, "--port", "0", expected=1)
        self.case.cli("owner", "init", "--db", self.case.db, expected=1)
        self.assertFalse(owner.configured(self.case.db))

    def test_trusted_browser_absolute_lifetime(self):
        c = self.case
        with c.serve(c.db) as port:
            grant = owner.pairing_code(c.db, c.test_password, "测试", datetime.now(timezone.utc))
            for trust, status in [(1,401),(True,200),(True,401)]:
                with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                    conn.request("POST", "/api/pair", json.dumps(dict(code=grant,trusted=trust)),
                                 {"Content-Type":"application/json", "Origin":f"http://127.0.0.1:{port}",
                                  "X-Tianshu-Local":"1"})
                    reply = conn.getresponse()
                    self.assertEqual(reply.status,status)
                    if status == 200:
                        cookie = reply.getheader("Set-Cookie")
                        self.assertIn("Max-Age=1209600", cookie)
                        session = cookie.split(";")[0].split("=")[1]
        now = datetime.now(timezone.utc)
        owner.authenticate(c.db,session,now+timedelta(days=13))
        with self.assertRaises(ValueError):
            owner.authenticate(c.db,session,now+timedelta(days=14))

    def test_pair_only_from_same_origin_logout_and_cross_owner_isolation(self):
        c = self.case
        now = datetime.now(timezone.utc)
        with c.serve(c.db) as port:
            locked = json.loads(c.request(port, "/api/access", Cookie=""))
            self.assertEqual(locked, {"state": "locked"})
            for resource in ("runs", "chart", "pools", "session", "rotation", "events", "tracking",
                             "outbox", "reviews", "studies", "shadows"):
                c.request(port, "/api/" + resource, expected=401, Cookie="")
            grant = owner.pairing_code(c.db, c.test_password, "临时浏览器", datetime.now(timezone.utc))
            body = json.dumps(dict(code=grant))
            headers = {"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{port}",
                       "X-Tianshu-Local": "1"}

            def post(path, data, expected, extra=None):
                with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
                    conn.request("POST", path, data, headers | (extra or {}))
                    result = conn.getresponse()
                    self.assertEqual(result.status, expected)
                    self.assertNotIn(grant, result.read().decode())
                    return result.getheader("Set-Cookie")

            for edit in ({"Origin": "http://localhost.invalid"}, {"X-Tianshu-Local": "0"},
                         {"Content-Type": "text/plain"}, {"Sec-Fetch-Site": "same-site"}):
                self.assertIsNone(post("/api/pair", body, 403, edit))
            post("/api/pair?code=forbidden", body, 404)
            post("/api/pair", '{"code":"a","code":"b"}', 401)
            cookie = post("/api/pair", body, 200)
            self.assertTrue(all(flag in cookie for flag in ("Secure", "SameSite=Strict", "HttpOnly", "Path=/api/")))
            post("/api/pair", body, 401)
            token = cookie.split(";", 1)[0]
            device = json.loads(c.request(port, "/api/access", Cookie=token))
            self.assertEqual(device["device"], "临时浏览器")
            latest = json.loads(c.request(port, "/api/runs?focus=latest", Cookie=token))[0]
            self.assertEqual(device["heads"], dict(close=latest["batch_ref"], tape=None, event=None))
            other = c.directory / "other.sqlite"
            owner.initialize(other, secrets.token_urlsafe(24), now)
            with self.assertRaises(ValueError):
                owner.authenticate(other, token.split("=", 1)[1], datetime.now(timezone.utc))
            self.assertIn("Max-Age=0", post("/api/logout", "{}", 200, {"Cookie": token}))
            c.request(port, Cookie=token, expected=401)
            self.assertTrue(json.loads(c.request(port)))

    def test_committed_heads_are_separate_and_follow_only_visible_records(self):
        db = self.case.directory / "isolated.sqlite"
        data, rights, start = seed()
        empty = dict(close=None, event=None, tape=None)
        self.assertEqual(_heads(db, start), empty)
        self.assertFalse(db.exists())
        ingest_session(db, data, rights, start)
        tape = _heads(db, start)
        self.assertRegex(tape["tape"], r"^[a-f0-9]{64}$")
        self.assertEqual(tape, empty | {"tape": tape["tape"]})
        # The live clock and late verification can change during a read.
        # They do not indicate that a new batch arrived.
        public_session(db, start + timedelta(seconds=1), False)
        self.assertEqual(_heads(db, start + timedelta(seconds=1)), tape)
        raw, ref, permit = workbench.fixture("daily", day=data["trade_date"])
        close = datetime.fromisoformat(ref["as_of"])
        result = analyze(raw, ref, close, permit)
        save(db, result, close)
        save(db, result, close)
        self.assertEqual(_heads(db, start), tape)
        batch = _heads(db, close)
        self.assertEqual(batch, tape | {"close": public_runs(db, close, False)[0]["batch_ref"]})
        event_at = close + timedelta(seconds=4)
        ingest_events(db, *event_fixture(result), event_at)
        self.assertEqual(_heads(db, close), batch)
        update = _heads(db, event_at)
        self.assertRegex(update["event"], r"^[a-f0-9]{64}$")
        self.assertEqual(update, batch | {"event": update["event"]})
        # A declaration alone must wake the tracking page, without leaking
        # any of its fields or advancing the quote and news cursors.
        declared = event_at + timedelta(seconds=1)
        change = tracking_fixture(result)
        save_tracking(db, change, declared)
        self.assertEqual(_heads(db, event_at), update)
        tracked = _heads(db, declared)
        self.assertRegex(tracked["tracking"], r"^[a-f0-9]{64}$")
        self.assertEqual(tracked, update | {"tracking": tracked["tracking"]})
        save_tracking(db, change, declared)
        demo = sample(mode="synthetic")
        save(db, demo, declared)
        save_tracking(db, tracking_fixture(demo), declared, demo=True)
        self.assertEqual(_heads(db, declared), tracked)
        cancel = change | dict(change_id="cancel", known_at=declared.isoformat(),
                               watch=dict(active=False, above=None, below=None))
        del cancel["position"]
        save_tracking(db, cancel, declared)
        self.assertNotEqual(_heads(db, declared)["tracking"], tracked["tracking"])
