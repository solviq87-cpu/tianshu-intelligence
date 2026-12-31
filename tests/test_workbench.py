"""Synthetic, isolated contract runs. The test permit grants no real data rights."""

from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Timer
import unittest
from urllib.parse import urlsplit

from tianshu.archive import save
from tianshu import owner
from tianshu.access import cookie_name
from tianshu.pipeline import _scheduled_closure, analyze
from tianshu.web import public_runs
from tools.verify_daily import SSE_COLUMNS, verify_daily


ROOT = Path(__file__).resolve().parents[1]
CLI = [sys.executable, "-B", "-m", "tianshu"]
AS_OF = datetime.fromisoformat("2020-01-02T15:08:00+08:00")


def fixture(mode="historical", *, day="2020-01-02", hour=15):
    """Create fictitious inputs from scratch, never a copy of any private data."""
    entity = "SZ:stock:990099"
    close = datetime.fromisoformat(f"{day}T{hour:02d}:00:00+08:00")
    as_of = (close + timedelta(minutes=8)).isoformat()
    batch = "test-only"
    source = "unit-local"
    common = dict(trade_date=day, batch_id=batch)
    proof = dict(common, source=source, known_at=as_of)
    clear = dict(covered=True, blocked=False, reason="合成风险条件未触发")
    ref = dict(session_close=close.isoformat(), as_of=as_of,
               source=source, batch_id=batch, closes={entity: 102}, reference_closes={entity: 100})
    ref["quote_origin"] = dict(upstream="unit-primary", evidence_ref="private-test-quote")
    ref["benchmark"] = dict(source="unit-price", upstream="unit-secondary",
                            evidence_ref="private-test-price-reference", batch_id="test-reference",
                            trade_date=day, source_time=close.isoformat(),
                            received_time=as_of, known_at=as_of)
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
    permit = dict(common, mode=mode, evidence_ref="private-test-marker",
                  sources=[source, "unit-primary", "unit-price", "unit-secondary"],
                  calendar=dict(scope, is_open=True, session_close=ref["session_close"]),
                  master=dict(scope, securities={entity: security}),
                  local_analysis_and_archive=True,
                  valid_until=(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat())
    return data, ref, permit


def exchange_fixture(source):
    """Fictitious exchange-shaped close. No vendor data or access rights."""
    day = "2026-07-07"
    data, ref, permit = fixture(day=day)
    stock, = data["evidence"]
    sh = source == "SSE"
    code = "609999" if sh else "009999"
    entity = ("SH" if sh else "SZ") + ":stock:" + code
    master = permit["master"]["securities"]
    master[entity] = master.pop(stock["entity_id"])
    permit["sources"].append(source)
    del stock["amount"], stock["amount_unit"], stock["turnover_pct"]
    now = day + "T15:35:00+08:00"
    stock.update(entity_id=entity, known_at=now)
    data["market"]["known_at"] = now
    ref.update(source=source, as_of=now, closes={entity: 11}, reference_closes={entity: 10})
    ref["quote_origin"]["upstream"] = source
    record = dict(entity_id=entity, source=source, quality="available", batch_id=ref["batch_id"],
                  received_time=day + "T15:31:00+08:00")
    if sh:
        snap = [stock["name"], 11, 10, 1, 4_998_900, 500_000, 10, 10, [], [], 11, 9,
                "E110    ", 200, 0, 20, 0, 11, 9, 100, 1100, "", "N", "D0      "]
        record.update(select=SSE_COLUMNS, raw_close=dict(code=code, date=20260707, time=153000, snap=snap))
    else:
        quote = dict(code=code, name=stock["name"], now="11.00", close="10.00", delta="1.00",
                     open="10.00", high="11", low="9", volume=5000, amount=4_998_900,
                     marketTime=day + " 15:30:00", volumeAhT=1, amountAhT=1100,
                     tradingPhaseCode1="00", tradingPhaseCode2="00", isCDR=False,
                     isDelisting=None, picupdata=[["15:00", "11.00"], ["15:30", "11.00"]])
        record["raw_close"] = dict(code="0", datetime=day + " 15:30", message="成功", data=quote)
    data["observations"] = [record]
    return data, ref, permit


def measured_fixture(source="SZSE"):
    data, ref, permit = exchange_fixture(source)
    stock, = data["evidence"]
    del stock["factors"]["volumeScore"], stock["factors"]["breakoutScore"]
    stock["measurements"] = {}
    for field, value in (("turnover_pct", 2), ("volume_ratio", 2)):
        provider, upstream = "unit-" + field, "origin-" + field
        permit["sources"].extend([provider, upstream])
        stock["measurements"][field] = dict(
            schema_version=0, entity_id=stock["entity_id"], source=provider, quality="available",
            source_time="2026-07-07T15:30:00+08:00", received_time="2026-07-07T15:31:00+08:00",
            payload=dict(entity_id=stock["entity_id"], trade_date=stock["trade_date"],
                         batch_id=ref["batch_id"], upstream=upstream, known_at=stock["known_at"],
                         evidence_ref="private-test-" + field, **{field: value}))
    return data, ref, permit


def breadth_fixture(mode="historical"):
    data, ref, permit = fixture(mode)
    market = data["market"]
    del market["scores"]["breadthScore"]
    permit["sources"].extend(["unit-breadth", "unit-partition"])
    market["breadth"] = dict(
        schema_version=0, entity_id="CN:market:A", source="unit-breadth", quality="available",
        source_time=ref["session_close"], received_time=ref["as_of"],
        payload=dict(entity_id="CN:market:A", trade_date=market["trade_date"], batch_id=ref["batch_id"],
                     known_at=market["known_at"], upstream="unit-partition", evidence_ref="private-test-members",
                     universe_size=5, qualified_observed=4, qualified_up=2, qualified_down=1, qualified_flat=1))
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
        now = datetime.now(timezone.utc)
        if not hasattr(self, "test_password"):
            self.test_password = secrets.token_urlsafe(24)
        if not owner.configured(db):
            owner.initialize(db, self.test_password, now)
        code = owner.pairing_code(db, self.test_password, "隔离测试", now)
        self.test_session = owner.pair(db, code, now)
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
            headers.setdefault("Cookie", cookie_name(port) + "=" + self.test_session)
            conn.request("GET", path, headers=headers)
            response = conn.getresponse()
            self.assertEqual(response.status, expected)
            self.assertEqual(response.getheader("Cache-Control"), "no-store")
            body = response.read().decode()
            self.assertNotIn("private-test-marker", body)
            return body

    def test_cancelled_header_or_body_does_not_trigger_a_second_response(self):
        from unittest.mock import Mock, patch
        from tianshu.web import handler

        request = handler(self.db, True)
        for writes in ([BrokenPipeError()], [None, ConnectionResetError()], [None, TimeoutError()]):
            with self.subTest(writes=writes):
                obj = request.__new__(request)
                obj.path, obj.command, obj.request_version = "/api/access", "GET", "HTTP/1.1"
                obj.requestline = "GET /api/access HTTP/1.1"
                obj.close_connection = False
                obj.wfile = Mock()
                obj.wfile.write.side_effect = writes
                obj.do_GET()
                self.assertTrue(obj.close_connection)
                self.assertEqual(obj.wfile.write.call_count, len(writes))
        # A failure to read the archive still returns an error on a live socket.
        obj = request.__new__(request)
        obj.path, obj.command, obj.request_version = "/api/runs", "GET", "HTTP/1.1"
        obj.requestline, obj.wfile = "GET /api/runs HTTP/1.1", Mock()
        with patch("tianshu.web.public_runs", side_effect=OSError("private-detail")):
            obj.do_GET()
        header, body = [call.args[0] for call in obj.wfile.write.call_args_list]
        self.assertIn(b"500", header)
        self.assertIn("读取失败", body.decode())
        self.assertNotIn(b"private-detail", body)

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
        self.assertNotIn("refresh_after_ms", run)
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

    def test_historical_import_requires_permission_through_first_commit(self):
        from unittest.mock import patch
        from tianshu.__main__ import ingest
        from tianshu.archive import list_runs
        from tianshu.review import capture_review

        data, ref, permit = fixture()
        paths = [self.directory / name for name in ("snapshot", "reference", "permit")]
        expiry = AS_OF + timedelta(minutes=1)
        for path, obj in zip(paths, (data, ref, permit | {"valid_until": expiry.isoformat()})):
            path.write_text(json.dumps(obj), encoding="utf-8")

        for target, original in (("tianshu.__main__.analyze", analyze),
                                 ("tianshu.review.capture_review", capture_review)):
            with self.subTest(target=target), patch("tianshu.__main__.datetime") as clock:
                self.db = self.directory / (target + ".sqlite")
                clock.now.return_value = AS_OF

                def expire(*args, **kwargs):
                    result = original(*args, **kwargs)
                    clock.now.return_value = expiry
                    return result

                with patch(target, side_effect=expire), self.assertRaisesRegex(ValueError, "历史.*许可"):
                    ingest(self.db, *paths)
                self.assertEqual(list_runs(self.db, expiry), [])
        self.ingest(data, ref, permit)
        row, = list_runs(self.db, datetime.now(timezone.utc))[0]["rows"]
        self.assertEqual(row["notification"], "不发送")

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

    def test_workbench_links_only_the_frozen_risk_evidence(self):
        data, ref, permit = fixture()
        stock, = data["evidence"]
        data["market"]["source"] = "unit-market"
        stock["source"] = "https://example.invalid/private-source"
        permit["sources"].extend(["unit-market", stock["source"], "unit-notices"])
        trigger = dict(title="测试风险公告", published_at="2020-01-02T06:00:00.123456Z",
                       known_at="2020-01-02T14:07:00+08:00")
        stock["announcements"].update(source="unit-notices", items=[
            dict(trigger, entity_id=stock["entity_id"], blocked=True),
            dict(trigger, entity_id=stock["entity_id"], blocked=False, title="private-test-unrelated"),
        ])
        self.ingest(data, ref, permit)
        with self.serve(self.db) as port:
            body = self.request(port)
        self.assertNotIn("private-test-", body)
        self.assertNotIn("private-source", body)
        run, = json.loads(body)
        row, = run["rows"]
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(run["market_evidence"], dict(source="unit-market", known_at=ref["as_of"]))
        self.assertEqual(row["stock_evidence"], dict(source="来源详见本机留档", known_at=stock["known_at"]))
        self.assertEqual(row["announcement_evidence"], dict(source="unit-notices", events=[trigger]))

    def test_historical_download_keeps_original_cutoff_and_later_receipt(self):
        data, ref, permit = fixture()
        data["decision_at"] = ref["as_of"]
        ref["as_of"] = "2020-01-03T10:05:00+08:00"
        later = "2020-01-03T10:00:00+08:00"
        data["observations"][0]["received_time"] = later
        ref["benchmark"]["received_time"] = later
        self.ingest(data, ref, permit)
        with self.serve(self.db) as port:
            body = self.request(port)
            self.assertNotIn("private-test-price-reference", body)
            run, = json.loads(body)
        row, = run["rows"]
        self.assertEqual((run["as_of"], run["verified_at"]), (data["decision_at"], ref["as_of"]))
        self.assertEqual((run["benchmark_source"], run["benchmark_time"]),
                         (ref["benchmark"]["source"], ref["benchmark"]["source_time"]))
        self.assertEqual((run["benchmark_known"], run["benchmark_received"]), (data["decision_at"], later))
        self.assertEqual((row["received_time"], row["notification"]), (later, "不发送"))
        self.assertEqual(row["status"], "eligible")
        # A later retrieval cannot authorise using information first known after the decision.
        for field in ("calendar", "master"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                analyze(data, ref, AS_OF + timedelta(days=1),
                        permit | {field: permit[field] | {"known_at": later}})
        with self.assertRaises(ValueError):
            analyze(data, ref | {"benchmark": ref["benchmark"] | {
                "known_at": "2020-01-02T15:08:01+08:00"}}, AS_OF + timedelta(days=1), permit)
        for invalid in [
            {k: v for k, v in data.items() if k != "decision_at"},
            data | {"decision_at": later, "expires_at": ref["as_of"]},
            data | {"decision_at": data["expires_at"]},
            data | {"decision_at": "2020-01-02T14:59:59+08:00"},
            data | {"market": data["market"] | {"known_at": later}},
            data | {"evidence": [data["evidence"][0] | {"known_at": later}]},
            data | {"observations": [data["observations"][0] | {
                "source_time": "2020-01-02T15:08:01+08:00"}]},
        ]:
            with self.assertRaises(ValueError):
                analyze(invalid, ref, AS_OF + timedelta(days=1), permit)
        data, ref, permit = fixture("daily")
        with self.assertRaises(ValueError):
            analyze(data | {"decision_at": ref["as_of"]}, ref, AS_OF, permit)

    def test_simulated_providers_are_rejected_even_if_listed_in_scope(self):
        for part, name in (("market", "模 拟 行 情"), ("market", "模拟_行情"), ("market", "测试_数据"),
                           ("stock", "ＤＥＭＯ-market"),
                           ("notice", "演示数据"), ("benchmark", "fixture-price"),
                           ("secondary", "simulated feed"), ("measure", "ＭＯＣＫ"),
                           ("origin", "test-turnover")):
            data, ref, permit = measured_fixture()
            stock, = data["evidence"]
            reading = stock["measurements"]["turnover_pct"]
            record = {"market": data["market"], "stock": stock, "notice": stock["announcements"],
                      "benchmark": ref["benchmark"], "secondary": ref["benchmark"],
                      "measure": reading, "origin": reading["payload"]}[part]
            record["upstream" if part in ("secondary", "origin") else "source"] = name
            permit["sources"].append(name)
            with self.subTest(part=part), self.assertRaisesRegex(ValueError, "合成或模拟"):
                analyze(data, ref, datetime.now(timezone.utc), permit)

    def test_observation_feed_cannot_supply_daily_decision_inputs_via_a_licensed_wrapper(self):
        for field in ("master", "calendar", "market", "stock", "notice", "measure"):
            data, ref, permit = measured_fixture()
            data["mode"] = permit["mode"] = "daily"
            stock, = data["evidence"]
            feed = "api.tickflow.org"
            permit["sources"].append(feed)
            if field in ("master", "calendar"):
                data[field + "_source"] = permit[field]["source"] = feed
            elif field == "measure":
                stock["measurements"]["volume_ratio"]["payload"]["upstream"] = feed
            else:
                {"notice": stock["announcements"], "stock": stock, "market": data["market"]}[field]["source"] = feed
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "仅供观察"):
                analyze(data, ref, datetime.fromisoformat(ref["as_of"]), permit)

    def test_missing_or_unapproved_sources_do_not_enter_archive(self):
        data, ref, permit = fixture()
        for invalid in ("未知", "未核实", "Ｎ／Ａ", "unknown", "?", "-"):
            with self.subTest(invalid=invalid):
                self.ingest(data, ref, permit | {"evidence_ref": invalid}, expected=1)
        for missing in ("benchmark", "quote_origin"):
            self.ingest(data, ref={k: v for k, v in ref.items() if k != missing},
                        permit=permit, expected=1)
        for provider in permit["sources"]:
            permitted = [s for s in permit["sources"] if s != provider]
            self.ingest(data, ref, permit | {"sources": permitted}, expected=1)
        for patch in ({"source": "unapproved"}, {"source": "synthetic"}, {"evidence_ref": ""},
                      {"trade_date": "2020-01-01"}, {"known_at": "2020-01-02T14:00:00+08:00"},
                      {"source": ref["source"]}, {"upstream": ref["quote_origin"]["upstream"]},
                      {"source_time": "2020-01-02"}, {"source_time": None}):
            with self.subTest(patch=patch):
                self.ingest(data, ref | {"benchmark": ref["benchmark"] | patch}, permit, expected=1)
        self.ingest(data, ref | {"reference_closes": {data["evidence"][0]["entity_id"]: 99}},
                    permit, expected=1)
        ev, = data["evidence"]
        item = dict(entity_id=ev["entity_id"], title="合成公告", blocked=True,
                    published_at=ref["session_close"], known_at=ref["as_of"])
        for patch in ({}, {"source": " "}, {"source": "unapproved"}):
            with self.subTest(patch=patch):
                ev["announcements"] = {"items": [item], "covered": False} | patch
                self.ingest(data, ref, permit, expected=1)
        for malformed in ([item], {"details": [item]}, {"items": "无来源明细"}):
            ev["announcements"] = malformed
            self.ingest(data, ref, permit, expected=1)
        self.assertFalse(self.db.exists())

    def test_warning_name_overrides_false_flag_and_high_scores(self):
        names = ("ST测试", "*ST合成", "Ｓ＊ＳＴ测试", "测试退市", "测试退",
                 "XＤ*ＳＴ合成", "XRST合成", "dr *st合成")
        for i, name in enumerate(names):
            with self.subTest(name=name):
                data, ref, permit = fixture("daily")
                ev, = data["evidence"]
                ev["name"] = permit["master"]["securities"][ev["entity_id"]]["name"] = name
                run = analyze(data, ref, AS_OF, permit)
                row, = run["rows"]
                self.assertEqual(sum(rule["hit"] for rule in row["rules"]), 5)
                self.assertEqual(row["status"], "blocked")
                self.assertIn("简称", row["reasons"][0])
                db = self.directory / f"blocked-{i}.sqlite"
                save(db, run, AS_OF)
                self.assertEqual(public_runs(db, AS_OF, False)[0]["rows"][0]["notification"], "不发送")
        data, ref, permit = fixture("daily")
        with self.assertRaises(ValueError):
            analyze(data, ref, AS_OF, permit | {"evidence_ref": "未知"})

    def test_delayed_download_never_rewrites_the_information_set(self):
        data, ref, permit = fixture()
        data["decision_at"] = ref["as_of"]
        ref["as_of"] = "2020-01-03T10:05:00+08:00"
        data["evidence"][0]["known_at"] = "2020-01-02T15:02:00+08:00"
        for receipt in ("2020-01-02T15:04:00+08:00", "2020-01-02T15:08:01+08:00",
                        "2020-01-03T10:00:00+08:00"):
            data["observations"][0]["received_time"] = receipt
            row, = analyze(data, ref, AS_OF + timedelta(days=1), permit)["rows"]
            self.assertEqual(row["status"], "eligible")
        data, ref, permit = fixture("daily")
        data["evidence"][0]["known_at"] = ref["session_close"]
        with self.assertRaises(ValueError):
            analyze(data, ref, AS_OF, permit)

    def test_mutually_consistent_but_impossible_session(self):
        # Align all three files, including the claimed calendar, with the same
        # impossible A-share close. No mismatch or prior batch can mask it.
        for day, hour in (("2020-01-04", 10), ("2020-01-04", 15), ("2020-01-02", 10)):
            with self.subTest(day=day, hour=hour):
                self.db = self.directory / f"{day}-{hour}.sqlite"
                self.ingest(*fixture(day=day, hour=hour), expected=1)
                self.assertFalse(self.db.exists())

    def test_annual_closure_vetoes_an_incorrect_open_calendar(self):
        for day in ("2026-01-02", "2026-02-17", "2026-10-01", "2026-10-07"):
            with self.subTest(day=day):
                data, ref, permit = fixture(day=day)
                self.assertIs(permit["calendar"]["is_open"], True)
                with self.assertRaisesRegex(ValueError, "休市"):
                    analyze(data, ref, datetime.fromisoformat(ref["as_of"]), permit)
                self.ingest(data, ref, permit, expected=1)
                self.assertFalse(self.db.exists())
        data, ref, permit = fixture(day="2026-10-08")
        at = datetime.fromisoformat(ref["as_of"])
        self.assertEqual(analyze(data, ref, at, permit)["rows"][0]["status"], "eligible")
        permit["calendar"]["is_open"] = False
        with self.assertRaisesRegex(ValueError, "独立日历"):
            analyze(data, ref, at, permit)

    def test_announced_holidays_and_reopening_boundaries(self):
        # Weekday exclusions checked separately against the published calendars.
        for year, holidays in (
            (2026, "01-01 01-02 02-16 02-17 02-18 02-19 02-20 02-23 04-06 "
                   "05-01 05-04 05-05 06-19 09-25 10-01 10-02 10-05 10-06 10-07"),
            (2027, "01-01 02-05 02-08 02-09 02-10 02-11 02-12 04-05 05-03 "
                   "05-04 05-05 06-09 09-15 10-01 10-04 10-05 10-06 10-07"),
        ):
            closed = {date.fromisoformat(f"{year}-{day}") for day in holidays.split()}
            day = date(year, 1, 1)
            while day.year == year:
                expected = day.isoweekday() > 5 or day in closed
                self.assertEqual(_scheduled_closure(day), expected, day)
                day += timedelta(days=1)

    def test_daily_eligibility_review_and_expiry_on_injected_clock(self):
        data, ref, permit = fixture("daily")
        run = analyze(data, ref, AS_OF, permit)
        self.assertEqual(json.loads(run["session_evidence"]), [permit["calendar"], permit["master"]])
        save(self.db, run, AS_OF)
        save(self.db, run, AS_OF)
        for delta in (timedelta(days=1), timedelta(minutes=30), timedelta(microseconds=1)):
            self.assertEqual(public_runs(self.db, AS_OF - delta, False), [])
        stored, = public_runs(self.db, AS_OF, False)
        self.assertEqual(stored["rows"][0]["notification"], "待审核")
        self.assertEqual(public_runs(self.db, AS_OF, True), [])
        end = datetime.fromisoformat(data["expires_at"])
        self.assertEqual(stored["refresh_after_ms"], (end - AS_OF).total_seconds() * 1000)
        self.assertEqual(public_runs(self.db, end, False)[0]["rows"][0]["notification"], "已过期")
        rolled_back, = public_runs(self.db, AS_OF, False)
        self.assertTrue(rolled_back["expired"])
        self.assertNotIn("refresh_after_ms", rolled_back)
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

    def test_frozen_partial_conditions_are_visible_without_known_strategy_results(self):
        data, ref, permit = fixture()
        ev, = data["evidence"]
        del ev["turnover_pct"]
        ev.update(factors={"riskScore": 0, "fundFlowScore": False}, volume_ratio=1.5)
        data["market"]["scores"] = dict(riskScore=0, indexTrendScore=62, sentimentScore=False)
        self.ingest(data, ref, permit)
        with self.serve(self.db) as port:
            run, = json.loads(self.request(port))
        self.assertIsNone(run["regime"]["regime"])
        self.assertEqual(run["regime"]["observed"], {"指数趋势": "62", "市场风险分": "0"})
        self.assertIn("市场情绪", run["regime"]["missing"])
        row, = run["rows"]
        self.assertEqual((row["status"], row["rules"], row["notification"]), ("observe", [], "不发送"))
        partial = {p["name"]: p for p in row["partial_rules"]}
        self.assertEqual(sum(p["total"] for p in partial.values()), 14)
        self.assertFalse(any("hit" in p or "score" in p for p in partial.values()))
        self.assertEqual([p["name"] for p in partial.values() if p["independent"]], ["动量"])
        self.assertEqual(partial["动量"]["known"], 2)
        self.assertIn("量比 1.5", partial["突破"]["reasons"][1])
        flow, liquidity, risk = partial["质量"]["reasons"]
        self.assertIn("资金强度分值无效", flow)
        self.assertIn("流动性 30 分", liquidity)
        self.assertIn("未达", liquidity)
        self.assertIn("个股风险 0 分，要求 ≤ 45 分，达到", risk)

    def test_raw_amount_gate_and_factor_proof_survive_the_real_entry(self):
        data, ref, permit = fixture()
        ev, = data["evidence"]
        del ev["amount"], ev["turnover_pct"]
        ev.update(turnover_bp=200, volume_ratio=1.5,
                  amount_parts=dict(auction_cny=4_998_979.999, after_hours_cny=1_020,
                                    total_wan_cny=500))
        for field in ("breakoutScore", "volumeScore", "liquidityScore"):
            del ev["factors"][field]
        self.ingest(data, ref, permit)
        with self.serve(self.db) as port:
            run, = json.loads(self.request(port))
        row, = run["rows"]
        self.assertEqual((row["amount"], row["turnover"]), ("4999999.999", "2.00"))
        self.assertEqual((row["status"], row["notification"]), ("blocked", "不发送"))
        self.assertIn("成交额不足500万元", row["reasons"])
        self.assertIn("量比 1.5", row["rules"][2]["reasons"][1])
        self.assertIn("流动性 30 分", row["rules"][3]["reasons"][1])
        self.db = self.directory / "unconfirmed.sqlite"
        ev["amount_parts"]["auction_cny"] = 4_998_980
        ev["turnover_bp"] = None
        self.ingest(data, ref, permit)
        row, = public_runs(self.db, AS_OF, False)[0]["rows"]
        self.assertEqual((row["status"], row["turnover"]), ("observe", None))
        self.db = self.directory / "conflict.sqlite"
        ev.update(turnover_bp=200, amount=5_001_000)
        self.ingest(data, ref, permit, expected=1)
        self.assertFalse(self.db.exists())
        del ev["amount"]
        self.ingest(data, ref, permit)
        row, = public_runs(self.db, AS_OF, False)[0]["rows"]
        self.assertEqual((row["amount"], row["status"]), ("5000000.000", "eligible"))

    def test_native_close_matches_the_same_pipeline_and_archive(self):
        for source, expected in (("SSE", "eligible"), ("SZSE", "observe")):
            data, ref, permit = exchange_fixture(source)
            now = datetime.fromisoformat(ref["as_of"])
            run = analyze(data, ref, now, permit)
            self.assertEqual(json.loads(run["frozen_inputs"]), [ref, data])
            self.db = self.directory / (source + ".sqlite")
            self.ingest(data, ref, permit)
            self.ingest(data, ref, permit)
            with self.serve(self.db) as port:
                stored, = json.loads(self.request(port))
            row, = stored["rows"]
            self.assertNotIn("raw_close", json.dumps(stored))
            self.assertEqual((row["amount"], row["status"]), ("5000000.000", expected))
            self.assertEqual((row["pct"], row["notification"]), ("+10.00", "不发送"))
            self.assertEqual(row["source_time"], "2026-07-07T15:30:00+08:00")
            self.assertEqual(row["turnover"], "2.00" if source == "SSE" else None)
            if source == "SZSE":
                self.assertIn("换手率缺失或无效", row["reasons"])
                data["evidence"][0]["turnover_pct"] = 2
                self.assertEqual(analyze(data, ref, now, permit)["rows"][0]["status"], "eligible")
            raw = data["observations"][0]["raw_close"]
            if source == "SSE":
                raw["snap"][4] -= 1
            else:
                raw["data"]["amount"] -= 1
            low, = analyze(data, ref, now, permit)["rows"]
            self.assertEqual((low["status"], low["amount"]), ("blocked", "4999999.000"))
            data["evidence"][0]["amount"] = 5_000_001
            with self.assertRaises(ValueError):
                analyze(data, ref, now, permit)

    def test_native_close_rejects_false_independence_and_misbound_evidence(self):
        for source, relay in (("SSE", "yunhq.sse.com.cn:32042"), ("SZSE", "https://www.szse.cn/api/")):
            data, ref, permit = exchange_fixture(source)
            now = datetime.fromisoformat(ref["as_of"])
            obs = data["observations"]
            for name in (relay, "上海证券交易所" if source == "SSE" else "深交所"):
                bench = ref["benchmark"] | {"upstream": name}
                with self.assertRaisesRegex(ValueError, "共用上游"):
                    verify_daily(ref | {"benchmark": bench}, obs)
            with self.assertRaises(ValueError):
                verify_daily(ref | {"quote_origin": ref["quote_origin"] | {"upstream": "other"}}, obs)
            for patch in ({"quality": "stale"}, {"received_time": ref["session_close"]},
                          {"source_time": ref["as_of"]}, {"entity_id": "BJ:stock:990099"}):
                with self.subTest(patch=patch), self.assertRaises(ValueError):
                    verify_daily(ref, [obs[0] | patch])
            stock = data["evidence"][0]
            for patch in ({"amount_unit": "万元"}, {"amount": 4_998_900},
                          {"amount_parts": dict(auction_cny=5_000_000, after_hours_cny=0, total_wan_cny=500)}):
                with self.subTest(patch=patch), self.assertRaises(ValueError):
                    analyze(data | {"evidence": [stock | patch]}, ref, now, permit)
            if source == "SSE":
                stock["turnover_pct"] = 200
                with self.assertRaises(ValueError):
                    analyze(data, ref, now, permit)
            else:
                obs[0]["raw_close"]["data"]["name"] = "合成另一证券"
                with self.assertRaises(ValueError):
                    analyze(data, ref, now, permit)

    def test_qualified_breadth_is_distinct_from_screened_subset_and_direct_scores(self):
        data, ref, permit = breadth_fixture()
        market = data["market"]
        counts = market["breadth"]["payload"]
        self.ingest(data, ref, permit)
        with self.serve(self.db) as port:
            body = self.request(port)
        self.assertNotIn("unit-partition", body)
        self.assertNotIn("private-test-", body)
        run, = json.loads(body)
        self.assertEqual((run["breadth"]["score"], run["rows"][0]["status"]), ("50.00", "eligible"))
        self.assertEqual(run["breadth"]["qualified_observed"], 4)
        counts.update(qualified_up=0, qualified_down=3)
        self.assertEqual(analyze(data, ref, AS_OF, permit)["breadth"]["score"], "0.00")
        counts.update(universe_size=4000, qualified_observed=4000, qualified_up=3, qualified_down=3996)
        self.assertEqual(analyze(data, ref, AS_OF, permit)["breadth"]["score"], "0.07")
        counts.update(universe_size=100001, qualified_observed=80000, qualified_up=40000, qualified_down=39999)
        market["scores"]["breadthScore"] = 50
        for blocked in (False, True):
            market["risk"]["blocked"] = blocked
            run = analyze(data, ref, AS_OF, permit)
            self.assertIsNone(run["breadth"]["score"])
            row, = run["rows"]
            self.assertEqual(row["status"], "blocked" if blocked else "observe")
            self.assertEqual(row["risk"][0][1], "block" if blocked else "unknown")
            self.assertEqual(sum(s["hit"] for s in row["rules"]), 5)

    def test_breadth_reserves_out_of_range_returns_without_dropping_the_close(self):
        data, ref, permit = breadth_fixture("daily")
        counts = data["market"]["breadth"]["payload"]
        counts.update(qualified_observed=5, qualified_up=3)
        quote = data["observations"][0]["payload"]
        entity = quote["entity_id"]
        ref["reference_closes"][entity] = quote["reference_close_cny"] = 250
        ref["closes"][entity] = quote["close_cny_unadjusted"] = 500
        self.assertEqual(analyze(data, ref, AS_OF, permit)["breadth"]["score"], "60.00")
        # +100.004% displays as +100.00%, but cannot count in the original partition.
        ref["closes"][entity] = quote["close_cny_unadjusted"] = Decimal("500.01")
        with self.assertRaisesRegex(ValueError, "合格覆盖"):
            analyze(data, ref, AS_OF, permit)
        counts.update(qualified_observed=4, qualified_up=0, qualified_down=3)
        run = analyze(data, ref, AS_OF, permit)
        self.assertEqual((run["breadth"]["score"], run["rows"][0]["price"]), ("0.00", "500.01"))

    def test_market_coverage_conflict_or_bad_provenance_cannot_be_ignored(self):
        data, ref, permit = breadth_fixture()
        market = data["market"]
        packet = market["breadth"]
        counts = packet["payload"]
        for patch in ({"qualified_up": True}, {"qualified_down": 0}, {"universe_size": 3},
                      {"universe_size": 4, "qualified_up": 0, "qualified_down": 3},
                      {"entity_id": "SH:stock:600001"}, {"trade_date": "2020-01-01"},
                      {"batch_id": "other"}, {"known_at": "2020-01-02T15:09:00+08:00"},
                      {"upstream": "unlisted"}, {"evidence_ref": "未知"}):
            packet["payload"] = counts | patch
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                analyze(data, ref, AS_OF, permit)
        packet["payload"] = counts
        market["scores"]["breadthScore"] = 49
        self.ingest(data, ref, permit, expected=1)
        self.assertFalse(self.db.exists())

    def test_separate_measurements_bind_to_the_same_close(self):
        data, ref, permit = measured_fixture()
        readings = data["evidence"][0]["measurements"]
        reading = readings["turnover_pct"]
        for name in (reading["source"], reading["payload"]["upstream"]):
            self.ingest(data, ref, permit | {"sources": [s for s in permit["sources"] if s != name]},
                        expected=1)
        self.ingest(data, {k: v for k, v in ref.items() if k != "benchmark"}, permit, expected=1)
        self.assertFalse(self.db.exists())
        self.ingest(data, ref, permit)
        with self.serve(self.db) as port:
            body = self.request(port)
        row, = json.loads(body)[0]["rows"]
        self.assertEqual((row["status"], row["turnover"]), ("eligible", "2"))
        self.assertIn("量比 2", row["rules"][2]["reasons"][1])
        self.assertEqual(row["measurements"]["turnover_pct"]["source"], reading["source"])
        self.assertNotIn("private-test-", body)
        self.assertNotIn("origin-volume_ratio", body)
        del readings["turnover_pct"]
        row, = analyze(data, ref, datetime.fromisoformat(ref["as_of"]), permit)["rows"]
        self.assertEqual(row["status"], "observe")

    def test_measurement_conflicts_and_late_download(self):
        data, ref, permit = measured_fixture("SSE")
        now = datetime.fromisoformat(ref["as_of"])
        stock, = data["evidence"]
        readings = stock["measurements"]
        packet = readings["turnover_pct"]
        payload = packet["payload"]
        for patch in ({"quality": "stale"}, {"entity_id": "SZ:stock:009999"},
                      {"source_time": ref["session_close"].replace("15:", "14:")},
                      {"source_time": None}, {"received_time": "2026-07-07T15:36:00+08:00"}):
            readings["turnover_pct"] = packet | patch
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                analyze(data, ref, now, permit)
        for patch in ({"trade_date": "2026-07-06"}, {"batch_id": "other"}, {"evidence_ref": "未知"},
                      {"entity_id": "SH:stock:609998"}, {"known_at": ref["session_close"]},
                      {"turnover_pct": 3}, {"turnover_pct": True}, {"turnover_bp": 200}):
            readings["turnover_pct"] = packet | {"payload": payload | patch}
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                analyze(data, ref, now, permit)
        readings["turnover_pct"] = packet
        packet["received_time"] = "2026-07-08T10:00:00+08:00"
        ref["as_of"] = (now + timedelta(days=1)).isoformat()
        data["decision_at"] = now.isoformat()
        self.ingest(data, ref, permit)
        stock["volume_ratio"] = 1
        with self.assertRaisesRegex(ValueError, "冲突"):
            analyze(data, ref, now + timedelta(days=1), permit)
        del stock["volume_ratio"]
        readings["volume_ratio"]["payload"]["volume_ratio"] = 0
        with self.assertRaisesRegex(ValueError, "零占位"):
            analyze(data, ref, now + timedelta(days=1), permit)

    def test_native_source_clock_column_order_prices_units_and_state(self):
        data, ref, _ = exchange_fixture("SSE")
        obs, = data["observations"]
        raw = obs["raw_close"]
        changes = [{"select": SSE_COLUMNS.replace("name,last", "last,name")},
                   {"raw_close": raw | {"date": 2026070, "time": 7153000}},
                   {"raw_close": raw | {"code": "609998"}},
                   {"raw_close": raw | {"time": 152959}},
                   {"raw_close": raw | {"snap": raw["snap"][:-1]}}]
        for idx, value in [(2, 1), (3, 0), (5, 1), (10, 10), (12, "T110"), (13, True),
                           (17, 10), (18, 10), (20, 1), (23, "T0")]:
            snap = raw["snap"].copy()
            snap[idx] = value
            changes.append({"raw_close": raw | {"snap": snap}})
        for patch in changes:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                verify_daily(ref, [obs | patch])
        data, ref, _ = exchange_fixture("SZSE")
        obs, = data["observations"]
        raw = obs["raw_close"]
        with self.assertRaisesRegex(ValueError, "返回失败"):
            verify_daily(ref, [obs | {"raw_close": raw | {"message": "失败"}}])
        for patch in [{"code": "009998"}, {"marketTime": "2026-07-07"}, {"tradingPhaseCode2": "01"},
                      {"isST": True}, {"tradable": False}, {"isDelisting": True}, {"isCDR": True},
                      {"volume": 1}, {"amountAhT": 11}, {"high": "10.99"}, {"close": "11"},
                      {"deltaPercent": "-10.00"}, {"deltaPercent": "10.01"},
                      {"picupdata": [["15:00", "9"], ["15:30", "11"]]}]:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                verify_daily(ref, [obs | {"raw_close": raw | {"data": raw["data"] | patch}}])

    def test_conflicting_native_prices_and_shared_hosts_never_open_archive(self):
        data, ref, permit = exchange_fixture("SSE")
        data["observations"][0]["raw_close"]["snap"][17] = 10
        self.ingest(data, ref, permit, expected=1)

        data, ref, permit = exchange_fixture("SZSE")
        data["evidence"][0]["turnover_pct"] = 2
        q = data["observations"][0]["raw_close"]["data"]
        q.update(close="10.10", delta="0.90", deltaPercent="-8.91")
        ref["reference_closes"][data["evidence"][0]["entity_id"]] = 10.1
        self.ingest(data, ref, permit, expected=1)
        q["deltaPercent"] = "8.91"
        backup = "https://www.sse.org.cn/api/market/"
        permit["sources"].append(backup)
        self.ingest(data, ref | {"benchmark": ref["benchmark"] | {"upstream": backup}},
                    permit, expected=1)
        self.assertFalse(self.db.exists())
        self.ingest(data, ref, permit)

    def test_pending_daily_review_cannot_survive_china_midnight(self):
        data, ref, permit = fixture("daily")
        data["expires_at"] = "2020-01-03T16:00:00+08:00"
        save(self.db, analyze(data, ref, AS_OF, permit), AS_OF)
        midnight = datetime.fromisoformat("2020-01-02T16:00:00Z")
        last = midnight - timedelta(microseconds=1)
        active, = public_runs(self.db, last, False)
        self.assertEqual(active["refresh_after_ms"], 1)
        self.assertEqual(active["rows"][0]["notification"], "待审核")
        expired, = public_runs(self.db, midnight, False)
        self.assertNotIn("refresh_after_ms", expired)
        self.assertTrue(expired["expired"])
        self.assertEqual(expired["rows"][0]["notification"], "已过期")
