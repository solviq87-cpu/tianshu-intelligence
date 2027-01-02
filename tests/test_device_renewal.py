"""Local-only HTTP and HTTPS tests using a disposable owner store."""
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from http.client import HTTPSConnection, HTTPConnection
from http.server import ThreadingHTTPServer
import json
from pathlib import Path
import secrets
import ssl
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

from tianshu import owner, mobile, web

HOST = "127.0.0.1"


class DeviceTests(TestCase):
    def setUp(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        self.db = folder/"work.sqlite"
        self.password = secrets.token_urlsafe(24)
        self.at = datetime.now(timezone.utc)
        self.recovery = owner.initialize(self.db,self.password,self.at)
        self.time = self.enterContext(patch("tianshu.access.datetime"))
        self.time.now.side_effect = lambda tz:self.at
        self.key,self.cert = folder/"key.pem",folder/"cert.pem"
        subprocess.run(["openssl","req","-x509","-newkey","rsa:2048","-nodes","-days","1",
                        "-subj","/CN=localhost","-addext","subjectAltName=IP:"+HOST,
                        "-keyout",self.key,"-out",self.cert],check=True,capture_output=True,timeout=10)
        self.key.chmod(0o600)
        self.tls = ssl.create_default_context(cafile=str(self.cert))

    @contextmanager
    def serving(self, phone, port=0):
        with patch("tianshu.owner_cli.read_secret",return_value=self.password):
            service = (mobile.server(self.db,HOST,port,HOST,self.cert,self.key) if phone else
                       ThreadingHTTPServer((HOST,port),web.handler(self.db,False)))
            with service as http, patch("tianshu.access.DESKTOP_PORT",http_port:=http.server_port):
                thread = Thread(target=http.serve_forever,daemon=True)
                thread.start()
                try:
                    yield http_port
                finally:
                    http.shutdown()
                    thread.join(3)

    def call(self, phone, port, cookie="", action="access", body=None, status=200):
        conn = (HTTPSConnection(HOST,port,context=self.tls,timeout=4) if phone else
                HTTPConnection(HOST,port,timeout=4))
        scheme = "https" if phone else "http"
        headers = {"Origin":f"{scheme}://{HOST}:{port}","Content-Type":"application/json",
                   "X-Tianshu-Local":"1","Cookie":cookie}
        try:
            conn.request("GET" if body is None else "POST","/api/"+action,
                         None if body is None else json.dumps(body),headers)
            response = conn.getresponse()
            self.assertEqual(response.status,status)
            data = response.read()
            raw = response.getheader("Set-Cookie")
            if raw and action!="logout":
                for flag in ("Secure","HttpOnly","SameSite=Strict","Max-Age=31536000"):
                    self.assertIn(flag,raw)
            return json.loads(data) if status==200 else {},raw.split(";")[0] if raw else None
        finally:
            conn.close()

    def cycle(self,phone):
        with self.serving(phone) as port:
            grant = owner.pairing_code(self.db,self.password,"设备",self.at)
            _,first=self.call(phone,port,"","pair",dict(code=grant,trusted=True))
            info,_=self.call(phone,port,first)
            self.assertTrue(info["renewable"])
            self.assertFalse(info["renew_due"])
            if phone:
                self.call(phone,port,first,"research-watch",dict(code="000001.SZ",selected=True),403)
        self.at+=timedelta(days=16)
        with self.serving(phone,port):
            self.assertTrue(self.call(phone,port,first)[0]["renew_due"])
            _,second=self.call(phone,port,first,"renew-device",{})
            self.assertTrue(second and second!=first)
            self.assertIsNone(self.call(phone,port,first,"renew-device",{})[1])
            self.assertEqual(self.call(phone,port,first)[0]["state"],"paired")
        with self.serving(phone,port):
            fresh=self.call(phone,port,second)[0]
            self.assertEqual(info["view_id"],fresh["view_id"])
            self.assertFalse(fresh["renew_due"])
            self.assertEqual(self.call(phone,port,first)[0]["state"],"locked")
            device,=owner.devices(self.db,self.password,self.at)
            owner.revoke(self.db,self.password,device["device_id"],self.at)
            self.assertEqual(self.call(phone,port,second)[0]["state"],"locked")

    def test_desktop(self):
        self.cycle(False)

    def test_mobile_https(self):
        self.cycle(True)

    def test_valid_legacy_upgrade_and_independent_logout(self):
        renewed=[]
        for scope in owner.TRUSTED_SCOPES:
            old=owner.pair(self.db,owner.pairing_code(self.db,self.password,scope,self.at),self.at,trusted=True)
            self.assertTrue(owner.session_info(self.db,old,self.at,scope=scope)["renew_due"])
            new=owner.renew_device(self.db,old,self.at,scope)
            owner.session_info(self.db,new,self.at,scope=scope)
            renewed.append(new)
        self.at+=timedelta(days=35)
        with self.assertRaises(ValueError):
            owner.session_info(self.db,renewed[0],self.at,scope="phone-v1")
        owner.logout(self.db,renewed[0],self.at,scope="desktop-v1")
        with self.assertRaises(ValueError):
            owner.session_info(self.db,renewed[0],self.at,scope="desktop-v1")
        owner.session_info(self.db,renewed[1],self.at,scope="phone-v1")
        pending=owner.renew_device(self.db,renewed[1],self.at,"phone-v1")
        owner.recover(self.db,self.recovery,secrets.token_urlsafe(24),self.at)
        for value in (pending,renewed[1]):
            with self.assertRaises(ValueError):
                owner.session_info(self.db,value,self.at,scope="phone-v1")
