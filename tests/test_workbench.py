"""Synthetic, isolated contract runs. The test permit grants no real data rights."""

from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Timer
import unittest
from urllib.parse import urlsplit

from tianshu.archive import save
from tianshu.pipeline import analyze
from tianshu.web import public_runs


ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-B", "-m", "tianshu"]
AS_OF = datetime.fromisoformat("2020-01-02T15:08:00+08:00")


def fixture(mode="historical", *, day="2020-01-02", hour=15):
    """Create fictitious inputs from scratch, never a copy of any private data."""
    entity = "SZ:stock:990099"
    close = datetime.fromisoformat(f"{day}T{hour:02d}:00:00+08:00")
    as_of = (close + timedelta(minutes=8)).isoformat()
    batch = "test-only"
    source = "fixture-local"
    common = dict(trade_date=day, batch_id=batch)
    proof = dict(common, source=source, known_at=as_of)
    clear = dict(covered=True, blocked=False, reason="合成风险条件未触发")
    ref = dict(session_close=close.isoformat(), as_of=as_of,
               source=source, batch_id=batch, closes={entity: 102}, reference_closes={entity: 100})
    quote = dict(schema_version=0, entity_id=entity, source=source, quality="available",
                 source_time=ref["session_close"], received_time=(close + timedelta(minutes=1)).isoformat(),
                 payload=dict(common, entity_id=entity, trade_status="traded",
                              close_cny_unadjusted=102, reference_close_cny=100))
    market = dict(proof, risk=clear, scores=dict(breadthScore=50, indexTrendScore=50,
                  marketVolumeScore=50, riskScore=50, volatilityScore=50, sentimentScore=50))
    stock = dict(proof, entity_id=entity, name="合成测试股", sector="测试板块",
                 turnover_pct=3, amount=5_000_000, amount_unit="CNY", is_st=False, tradable=True,
                 sector_risk=clear.copy(), announcements=dict(source=source, covered=True, items=[]),
                 factors=dict(trendScore=80, relativeStrengthScore=80, maAlignmentScore=80,
                              breakoutScore=80, volumeScore=80, positionScore=80,
                              fundFlowScore=80, liquidityScore=80, riskScore=20,
                              oversoldScore=80, reversalScore=80))
    data = dict(mode=mode, expires_at=day + "T16:00:00+08:00", calendar_source=source,
                master_source=source, market=market, observations=[quote], evidence=[stock])
    scope = dict(source=source, trade_date=day, known_at=ref["session_close"])
    security = dict(name=stock["name"], sector=stock["sector"], is_st=False,
                    tradable=True, trade_status="traded")
    permit = dict(common, mode=mode, sources=[source], evidence_ref="private-test-marker",
                  calendar=dict(scope, is_open=True, session_close=ref["session_close"]),
                  master=dict(scope, securities={entity: security}),
                  local_analysis_and_archive=True,
                  valid_until=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    return data, ref, permit


class WorkbenchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.db = self.directory / "test.sqlite"
        self.process = dict(cwd=temp.name, env=dict(os.environ, PYTHONPATH=str(ROOT)),
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def cli(self, *args, expected=0):
        result = subprocess.run([*CLI, *args], timeout=15, **self.process)
        self.assertEqual(result.returncode, expected, result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertNotIn("private-test-marker", result.stdout + result.stderr)

    def ingest(self, data, ref, permit, expected=0):
        paths = []
        for name, obj in zip(("snapshot", "reference", "permit"), (data, ref, permit)):
            path = self.directory / (name + ".json")
            path.write_text(json.dumps(obj), encoding="utf-8")
            paths.append(path)
        self.cli("run", *paths, "--db", self.db, expected=expected)

    @contextmanager
    def serve(self, db):
        with subprocess.Popen([*CLI, "serve", "--port", "0", "--db", db], **self.process) as app:
            guard = Timer(15, app.kill)
            guard.start()
            try:
                line = app.stdout.readline()
                if not line:
                    self.fail(app.stderr.read())
                url = urlsplit(line.strip().split()[-1])
                self.assertEqual(url.hostname, "127.0.0.1")
                self.assertGreater(url.port, 0)
                yield url.port
            finally:
                guard.cancel()
                app.terminate()

    def request(self, port, path="/api/runs", expected=200, **headers):
        with closing(HTTPConnection("127.0.0.1", port, timeout=5)) as conn:
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            self.assertEqual(response.status, expected)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            body = response.read().decode()
            self.assertNotIn("private-test-marker", body)
            return body

    def test_cli_http_restart_conflict_and_restore(self):
        data, ref, permit = fixture()
        self.ingest(data, ref, permit)
        self.ingest(data, ref, permit)
        with self.serve(self.db) as port:
            self.assertIn("天枢智策", self.request(port, "/"))
            self.assertIn("api/runs", self.request(port, "/app.js"))
            self.assertTrue(self.request(port, "/app.css"))
            payload = json.loads(self.request(port))
            self.request(port, expected=403, Host="untrusted.invalid")
            self.request(port, expected=403, **{"Sec-Fetch-Site": "cross-site"})
            self.request(port, "/private/test.sqlite", expected=404)
        run, = payload
        row, = run["rows"]
        self.assertEqual((run["mode"], run["expired"]), ("historical", True))
        self.assertNotIn("frozen_inputs", run)
        self.assertNotIn("authorization_ref", run)
        self.assertNotIn("session_evidence", run)
        self.assertEqual((row["status"], row["notification"]), ("eligible", "不发送"))
        self.assertEqual((row["price"], row["prior"], row["pct"]), ("102", "100", "+2.00"))
        self.assertTrue(row["signal_id"] and row["reasons"] and row["risk"] and row["rules"])
        data["evidence"][0]["amount"] -= 1
        self.ingest(data, ref, permit, expected=1)
        with self.serve(self.db) as port:
            self.assertEqual(json.loads(self.request(port)), payload)
        copy = self.directory / "snapshot.sqlite"
        restored = self.directory / "restored.sqlite"
        self.cli("backup", self.db, copy)
        self.cli("backup", self.db, copy, expected=1)
        self.cli("backup", copy, restored)
        with self.serve(restored) as port:
            self.assertEqual(json.loads(self.request(port)), payload)

    def test_bad_proof_wrong_day_and_stale_never_open_archive(self):
        data, ref, permit = fixture()
        self.ingest(data, ref, permit | {"sources": []}, expected=1)
        self.ingest(data, ref, permit | {"mode": "daily"}, expected=1)
        self.ingest(data, ref, permit | {"batch_id": "different"}, expected=1)
        self.ingest(data, ref, permit | {"local_analysis_and_archive": False}, expected=1)
        self.ingest(data, ref, permit | {"valid_until": ref["as_of"]}, expected=1)
        data["observations"][0]["payload"]["trade_date"] = "2019-12-31"
        self.ingest(data, ref, permit, expected=1)
        data, ref, permit = fixture()
        data["observations"][0]["quality"] = "stale"
        self.ingest(data, ref, permit, expected=1)
        self.ingest(*fixture("daily"), expected=1)
        self.assertFalse(self.db.exists())

    def test_calendar_and_master_must_confirm_snapshot(self):
        data, ref, permit = fixture()
        calendar, master = permit["calendar"], permit["master"]
        entity, = master["securities"]
        security = master["securities"][entity]
        for field in ("calendar", "master"):
            with self.subTest(missing=field):
                self.ingest(data, ref, {k: v for k, v in permit.items() if k != field}, expected=1)
        for patch in ({"is_open": False}, {"session_close": "2020-01-02T14:59:00+08:00"}):
            with self.subTest(calendar=patch):
                self.ingest(data, ref, permit | {"calendar": calendar | patch}, expected=1)
        for patch in ({"name": "另一只测试股"}, {"trade_status": "suspended"}):
            with self.subTest(security=patch):
                disputed = master | {"securities": {entity: security | patch}}
                self.ingest(data, ref, permit | {"master": disputed}, expected=1)
        self.assertFalse(self.db.exists())

    def test_mutually_consistent_but_impossible_session(self):
        # Align all three files, including the claimed calendar, with the same
        # impossible A-share close. No mismatch or prior batch can mask it.
        for day, hour in (("2020-01-04", 10), ("2020-01-04", 15), ("2020-01-02", 10)):
            with self.subTest(day=day, hour=hour):
                self.db = self.directory / f"{day}-{hour}.sqlite"
                self.ingest(*fixture(day=day, hour=hour), expected=1)
                self.assertFalse(self.db.exists())

    def test_daily_eligibility_review_and_expiry_on_injected_clock(self):
        data, ref, permit = fixture("daily")
        run = analyze(data, ref, AS_OF, permit)
        self.assertEqual(json.loads(run["session_evidence"]), [permit["calendar"], permit["master"]])
        save(self.db, run, AS_OF)
        save(self.db, run, AS_OF)
        stored, = public_runs(self.db, AS_OF, False)
        self.assertEqual(stored["rows"][0]["notification"], "待审核")
        self.assertEqual(public_runs(self.db, AS_OF, True), [])
        end = datetime.fromisoformat(data["expires_at"])
        self.assertEqual(public_runs(self.db, end, False)[0]["rows"][0]["notification"], "已过期")
        with self.assertRaises(ValueError):
            analyze(data, ref, end, permit)
        hard_announcement = dict(
            source=data["master_source"], covered=False,
            items=[dict(entity_id=data["evidence"][0]["entity_id"],
                        title="合成公告拦截", blocked=True,
                        published_at=ref["session_close"], known_at=ref["as_of"])],
        )
        for patch, expected in [({"amount": 4_999_999}, "blocked"),
                                ({"announcements": hard_announcement,
                                  "turnover_pct": None}, "blocked"),
                                ({"turnover_pct": None}, "observe"),
                                ({"announcements": None}, "observe")]:
            with self.subTest(patch=patch):
                changed = data | {"evidence": [data["evidence"][0] | patch]}
                row, = analyze(changed, ref, AS_OF, permit)["rows"]
                self.assertEqual(row["status"], expected)

    def test_zero_hits_keeps_scanned_security(self):
        data, ref, permit = fixture()
        record = data["evidence"][0]
        record["turnover_pct"] = 1
        record["factors"] = dict.fromkeys(record["factors"], 0)
        record["factors"]["riskScore"] = 20
        quote = data["observations"][0]["payload"]
        quote["close_cny_unadjusted"] = ref["closes"][quote["entity_id"]] = 100
        self.ingest(data, ref, permit)
        with self.serve(self.db) as port:
            run, = json.loads(self.request(port))
        row, = run["rows"]
        self.assertEqual((row["status"], row["notification"]), ("no_match", "不发送"))
        self.assertTrue(row["rules"] and all(not rule["hit"] for rule in row["rules"]))

    def test_pending_daily_review_cannot_survive_china_midnight(self):
        data, ref, permit = fixture("daily")
        data["expires_at"] = "2020-01-03T16:00:00+08:00"
        save(self.db, analyze(data, ref, AS_OF, permit), AS_OF)
        midnight = datetime.fromisoformat("2020-01-02T16:00:00Z")
        last = midnight - timedelta(microseconds=1)
        self.assertEqual(public_runs(self.db, last, False)[0]["rows"][0]["notification"], "待审核")
        expired, = public_runs(self.db, midnight, False)
        self.assertTrue(expired["expired"])
        self.assertEqual(expired["rows"][0]["notification"], "已过期")
