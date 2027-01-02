"""HTTPS on loopback with a throwaway certificate and synthetic data only."""
from contextlib import closing
from datetime import datetime, timezone
from http.client import HTTPSConnection
import json
from pathlib import Path
import secrets
import shutil
import socket
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests.test_workbench import AS_OF, fixture
from tianshu import mobile, owner
from tianshu.archive import save
from tianshu.operations import service
from tianshu.pipeline import analyze

HOST = "127.0.0.1"


def now():
    return datetime.now(timezone.utc)


class MobileTests(TestCase):
    def setUp(self):
        tmp = Path(self.enterContext(TemporaryDirectory()))
        self.db, self.cert, self.key = (tmp / name for name in ("work.sqlite", "cert.pem", "key.pem"))
        self.args = self.db, HOST, 0, HOST, self.cert, self.key

    def test_explicit_private_pair_and_interactive_owner_required_before_listening(self):
        mobile._addresses("10.2.3.4", "10.2.3.5")
        for wrong in ("0.0.0.0", "203.0.113.1", "::", "100.64.1.2", "localhost", "169.254.2.3",
                      "192.168.0.1", HOST):
            for pair in (("192.168.0.1", wrong), (wrong, "192.168.0.1")):
                with self.assertRaises(ValueError):
                    mobile._addresses(*pair)
        with patch.object(mobile, "_PhoneServer") as listener:
            with patch("tianshu.owner_cli.read_secret", return_value=secrets.token_urlsafe(20)):
                with self.assertRaises(ValueError), mobile.server(*self.args):
                    pass
                owner.initialize(self.db, secrets.token_urlsafe(24), now())
                with self.assertRaises(ValueError), mobile.server(*self.args):
                    pass
            with patch("tianshu.owner_cli.sys.stdin.isatty", return_value=False):
                with self.assertRaisesRegex(ValueError, "交互终端"), mobile.server(*self.args):
                    pass
            listener.assert_not_called()

    @skipUnless(shutil.which("openssl"), "隔离测试需要 openssl 生成一次性证书")
    def test_tls_ip_certificate_single_use_pairing_and_revoke(self):
        password = secrets.token_urlsafe(24)
        owner.initialize(self.db, password, now())
        self.enterContext(patch("tianshu.owner_cli.read_secret", return_value=password))
        data, reference, permit = fixture()
        save(self.db, analyze(data, reference, AS_OF, permit), AS_OF)
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=IP:" + HOST,
                        "-keyout", self.key, "-out", self.cert], check=True, capture_output=True, timeout=10)
        self.key.chmod(0o640)
        with self.assertRaisesRegex(ValueError, "私钥"), mobile.server(*self.args):
            pass
        self.key.chmod(0o600)
        with patch.object(mobile, "_PhoneServer") as listener:
            with self.assertRaisesRegex(ValueError, "证书"), mobile.server(
                    self.db, "10.2.3.4", 0, "10.2.3.5", self.cert, self.key):
                pass
            listener.assert_not_called()
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        tls.load_verify_locations(cafile=self.cert)
        from unittest.mock import Mock
        library = Mock()
        library.read.return_value = ({"generation":"abc"}, {"generation":"abc","day":"2026-12-31"}, {})
        with patch.object(mobile,"shared_library",return_value=library) as build:
            http = self.enterContext(mobile.server(*self.args,research_spec=Path("history.json")))
            build.assert_called_once_with(self.db,Path("history.json"))
        self.assertIs(http.library,library)
        with self.assertRaisesRegex(ValueError, "工作台服务"), service(self.db):
            pass
        thread = Thread(target=http.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(http.shutdown)

        def request(path, status, body=None, **headers):
            with closing(HTTPSConnection(HOST, http.server_port, context=tls, timeout=3)) as conn:
                conn.request("GET" if body is None else "POST", path, body, headers=headers)
                res = conn.getresponse()
                self.assertEqual(res.status, status)
                self.assertEqual(res.getheader("Cache-Control"), "no-store")
                return res.read(), res.getheader("Set-Cookie")

        self.assertFalse(http.verify_request(None, ("10.1.2.3", 1234)))
        with socket.create_connection(http.server_address, timeout=3) as stalled:
            # A stalled handshake must not block other connections.
            request("/api/runs", 401)
            stalled.sendall(b"GET / HTTP/1.0\r\n\r\n")
            try:
                self.assertEqual(stalled.recv(256), b"")
            except ConnectionResetError:
                pass
        request("/", 403, Host=f"localhost:{http.server_port}")
        grant = owner.pairing_code(self.db, password, "临时手机", now())
        headers = {"Origin": "https://" + http.phone_authority, "Content-Type": "application/json",
                   "X-Tianshu-Local": "1"}
        body = json.dumps({"code": grant})
        request("/api/pair", 403, body, **(headers | {"Origin": "http://" + http.phone_authority}))
        request("/api/pair", 403, body, **headers, **{"Sec-Fetch-Site": "cross-site"})
        _, cookie = request("/api/pair", 200, body, **headers)
        request("/api/pair", 401, body, **headers)
        self.assertTrue(cookie.startswith("__Secure-"))
        for flag in ("Secure", "HttpOnly", "SameSite=Strict", "Path=/api/"):
            self.assertIn(flag, cookie)
        token = cookie.split(";", 1)[0]
        for endpoint in ("/api/history-market","/api/history-research"):
            data,_ = request(endpoint,200,Cookie=token)
            self.assertEqual(json.loads(data)["generation"],"abc")
        payload, _ = request("/api/runs", 200, Cookie=token)
        self.assertEqual(json.loads(payload)[0]["mode"], "historical")
        self.assertNotIn(b"private-test-marker", payload)
        device, = owner.devices(self.db, password, now())
        owner.revoke(self.db, password, device["device_id"], now())
        request("/api/runs", 401, Cookie=token)
        self.assertEqual(json.loads(request("/api/access", 200, Cookie=token)[0]), {"state": "locked"})
