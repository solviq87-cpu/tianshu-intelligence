"""Offline transport and scheduler checks. Stub decoder, no Parquet engine or data rights."""
from datetime import timedelta, timezone
from email.message import Message
from io import BytesIO
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_collection import inputs, endpoint
from tests.test_ths import A, fixture
from tianshu.collection import Reader
from tianshu.operations import verify_archive
from tianshu.scheduler import run
from tianshu.ths_dumps import local_file
from tianshu.ths_schedule import ENDPOINTS, HOST, collect_dump


class DumpBoundaries(TestCase):
    def setUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline")))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "unit.sqlite"
        self.plan, self.data, self.now = inputs("https://example.invalid/")
        self.key = self.root / "unit"
        self.key.touch(mode=0o600)
        self.secret = secrets.token_hex(20)
        self.key.write_text(self.secret)
        self.signature = secrets.token_hex(22)
        self.plan["sources"].append(HOST)
        self.plan["routes"]["daily"] = endpoint(ENDPOINTS["daily"], HOST, HOST) | dict(min_interval_ms=1)
        self.grant = dict(kinds=["daily-k", "daily-k-10d", "adjustment-factors"], evidence_ref="test-directory",
                          max_file_bytes=10000, max_bytes=10000, max_rows=100, use_daily=True,
                          download_host="objects.example.invalid")
        self.plan["financial_api"] = dict(key_file=str(self.key), valid_seconds=15,
                                          auction=False, market_dumps=self.grant)
        source = self.data.pop("daily")["snapshot"]
        del source["observations"]
        del source["evidence"][0]["amount"]
        self.now = self.now.replace(minute=35)
        self.data["daily_inputs"] = dict(snapshot=source,
            trading_scope=dict(trade_date=self.now.date().isoformat(), batch_id=self.plan["batch_id"],
                               upstream=HOST, evidence_ref="isolated-scope", daily="full_day", snapshot="full_day"))
        self.plan["routes"]["daily_inputs"] = endpoint("https://example.invalid/daily_inputs",
                                                        source["market"]["source"], "unit-local")
        self.reader = Reader(self.db, self.plan, lambda: self.now)
        self.frame = b"PAR1test-only" + (1).to_bytes(4, "little") + b"PAR1"
        self.calls = []
        self.enterContext(patch("tianshu.collection._download", self.download))
        self.host = self.grant["download_host"]
        self.valid = self.now + timedelta(minutes=4)

    def decode_stub(self, stream):
        self.assertEqual(stream.read(), self.frame)
        day = self.now.replace(hour=0, minute=0, second=0, microsecond=0)
        yield [dict(thscode=A[-6:]+".SZ", date_ms=int(day.timestamp())*1000, interval="1d", currency="CNY",
                    adjusted="none", high_price=102, open_price=102, close_price=102, low_price=102,
                    volume=100000, turnover=10200000)]

    def download(self, url, query, timeout, size, *, api_key=None, before_send=None):
        if before_send:
            before_send()
        self.calls.append(url.path)
        if url.hostname != HOST:
            self.assertIsNone(api_key)
            return json.dumps(self.data[url.path[1:]]).encode()
        self.assertEqual(api_key, self.secret)
        if url.geturl() == ENDPOINTS["primary"]:
            return 200, json.dumps(fixture("snapshot", [A], self.now)).encode()
        self.assertEqual(query, {})
        data = dict(presigned_url="https://"+self.host+"/part?signature="+self.signature,
                    presigned_url_expires_at=self.valid.astimezone(timezone.utc).isoformat())
        return 200, json.dumps(dict(code=0, request_id="sample", message="ok", data=data)).encode()

    def test_licensed_digest_and_local_daily_leg_still_needs_snapshot_and_independent_reference(self):
        with patch("tianshu.ths_dumps.HTTPSConnection") as connection:
            response = BytesIO(self.frame)
            response.status, response.chunked = 200, False
            response.headers = Message()
            response.headers["Content-Length"] = str(len(self.frame))
            response.getheader = response.headers.get
            client = connection.return_value
            client.getresponse.return_value = response
            summary = collect_dump(self.reader, "daily-k", decoder=self.decode_stub)
            self.assertEqual(summary["rows"], 1)
            client.request.assert_called_once_with("GET", "/part?signature="+self.signature,
                                                    headers={"Connection": "close"})
        self.now += timedelta(seconds=1)
        self.data["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.now.isoformat()
        def cycle():
            return run(self.db, self.plan, once=True, clock=lambda: self.now)["close"]["state"]
        self.assertEqual(cycle(), "new")
        self.assertEqual(cycle(), "complete")
        self.assertEqual(self.calls, ["/api/dump/market-dumps/daily-k/download-url", "/context",
                                      "/api/a-share/prices/snapshot", "/daily_inputs", "/reference"])
        self.assertEqual(verify_archive(self.db)["runs"], 1)
        for path in self.root.rglob("*"):
            if path.is_file() and path != self.key:
                for marker in (self.signature, self.host, self.secret):
                    self.assertNotIn(marker.encode(), path.read_bytes())

    def test_no_signing_without_decoder_no_redirects_and_no_cross_host_ticket(self):
        with self.assertRaises(ValueError):
            collect_dump(self.reader, "daily-k", decoder=None)
        self.assertFalse(self.calls)
        with patch("tianshu.ths_dumps.HTTPSConnection") as conn:
            self.host = "other.example.invalid"
            with self.assertRaises(ValueError):
                collect_dump(self.reader, "daily-k-10d", decoder=self.decode_stub)
            self.host = self.grant["download_host"]
            self.now = self.valid
            with self.assertRaises(ValueError):
                collect_dump(self.reader, "adjustment-factors", decoder=self.decode_stub)
            conn.assert_not_called()
            self.now += timedelta(seconds=1)
            self.valid = self.now + timedelta(minutes=2)
            conn.return_value.request.side_effect = OSError(self.signature)
            with self.assertRaises(ValueError) as error:
                collect_dump(self.reader, "daily-k", decoder=self.decode_stub)
            self.assertNotIn(self.signature, str(error.exception))
            self.assertEqual(self.reader.state["budgets"][HOST]["count"], 3)
            self.assertFalse(self.reader.state["receipts"])

    def test_only_private_unmodified_local_files(self):
        path = self.root / "sample"
        path.touch(mode=0o600)
        def local():
            return local_file(self.reader, "daily-k", path, decoder=self.decode_stub)
        path.write_bytes(self.frame[:-1])
        with self.assertRaises(ValueError):
            local()
        path.write_bytes(self.frame)
        path.chmod(0o644)
        with self.assertRaises(ValueError):
            local()
        path.chmod(0o600)
        def changing(stream):
            yield from self.decode_stub(stream)
            path.write_bytes(self.frame.replace(b"test", b"edit"))
        with self.assertRaises(ValueError):
            local_file(self.reader, "daily-k", path, decoder=changing)
        path.write_bytes(self.frame)
        self.assertEqual(local()["rows"], 1)
        self.assertFalse(self.calls)
