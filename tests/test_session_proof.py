"""Fictional clock and roster receipts. No provider or system clock is contacted."""
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tianshu.maintenance import status
from tianshu.session import analyze_session
from tianshu.session_store import ingest_session, public_session
from tests.test_refresh import seed
from tests.test_session import A, B, C, DAY, BATCH, packet, ts


def proof_fixture():
    snapshot, permit, now = seed()
    permit["sources"].extend(["unit-list", "unit-members", "unit-catalogue", "unit-clock", "unit-reference"])
    permit["master"]["upstream"] = "unit-catalogue"
    permit["market_roster"] = dict(trade_date=DAY, batch_id=BATCH, source="unit-list", upstream="unit-members",
                                   source_time=ts("09:00:00"), received_time=ts("09:01:00"), known_at=ts("09:02:00"),
                                   valid_until=ts("15:05:00"), scope="SH+SZ:A", entities=[A, B, C], complete=True,
                                   evidence_ref="private-list-original")
    permit["clock_policy"] = dict(source="unit-clock", upstream="unit-reference", tolerance_us=2000,
                                  evidence_ref="private-tolerance")
    snapshot["clock_samples"] = [dict(trade_date=DAY, batch_id=BATCH, source="unit-clock", upstream="unit-reference",
                                      local_time=ts("09:59:50"), reference_time=ts("09:59:50.001"),
                                      known_at=ts("09:59:51"), valid_until=ts("10:05:00"),
                                      uncertainty_us=500, evidence_ref="private-clock-reading")]
    q = packet(C, "09:50:01", "trade", 105)
    q["source"], q["payload"]["upstream"] = "unit-quote", "unit-origin"
    snapshot["observations"].append(q)
    return snapshot, permit, now


class SessionProofTests(TestCase):
    def test_clock_uncertainty_at_the_exact_fifteen_second_boundary_and_latest_failure(self):
        snapshot, permit, now = proof_fixture()
        a = analyze_session(snapshot, permit, now + timedelta(seconds=4, microseconds=998500))["rows"][0]
        self.assertTrue(a["timely"])
        later = now + timedelta(seconds=4, microseconds=998501)
        a = analyze_session(snapshot, permit, later)["rows"][0]
        self.assertTrue(a["fresh"])
        self.assertFalse(a["timely"] or a["formal"])
        reading = snapshot["clock_samples"][0]
        snapshot["clock_samples"].append(reading | dict(local_time=ts("09:59:52"),
            reference_time=ts("09:59:51.998499"), known_at=ts("09:59:53"), evidence_ref="private-new"))
        result = analyze_session(snapshot, permit, now)
        self.assertFalse(result["time_proof"]["valid"])
        self.assertIsNone(result["coverage"]["timely"])
        self.assertEqual(result["coverage"]["available"], 3)
        self.assertIsNone(result["coverage"]["market"]["covered_10m"])

    def test_independent_identity_comparison_and_expiry(self):
        snapshot, permit, now = proof_fixture()
        def market(instant=now):
            return analyze_session(snapshot, permit, instant)["coverage"]["market"]
        self.assertTrue(market()["covered_10m"])
        self.assertEqual(market(now + timedelta(seconds=1))["received_10m"], 2)
        scope = permit["market_roster"]
        scope["entities"][-1] = "SZ:stock:009999"
        self.assertEqual((market()["absent"], market()["outside"], market()["covered_10m"]), (1, 1, False))
        scope["valid_until"] = ts("10:00:00")
        self.assertIsNone(market()["total"])
        self.assertFalse(market()["valid"])

    def test_no_mismatched_or_reused_evidence(self):
        snapshot, permit, now = proof_fixture()
        for target, change in (
            ("market_roster", dict(upstream="unit-catalogue")),
            ("market_roster", dict(entities=[A, A, C])),
            ("market_roster", dict(trade_date="2026-07-08")),
            ("market_roster", dict(scope="CN:A")),
            ("market_roster", dict(known_at=ts("10:00:01"))),
            ("market_roster", dict(complete=False)),
            ("clock_policy", dict(upstream="unit-origin")),
            ("clock_policy", dict(tolerance_us=True)),
            ("sample", dict(batch_id="other")),
            ("sample", dict(known_at=ts("10:00:01"))),
            ("sample", dict(uncertainty_us=-1)),
        ):
            s, p = deepcopy(snapshot), deepcopy(permit)
            (s["clock_samples"][0] if target == "sample" else p[target]).update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                analyze_session(s, p, now)

    def test_persistence_redaction_same_batch_continuity_and_dashboard(self):
        snapshot, permit, now = proof_fixture()
        with TemporaryDirectory() as directory:
            db = Path(directory) / "trial.sqlite"
            ingest_session(db, snapshot, permit, now)
            report = status(db, now, False)
            self.assertEqual(report["coverage"]["market_total"], 3)
            self.assertTrue(report["coverage"]["market_covered_10m"])
            self.assertEqual(report["stages"]["clock_offset"]["p95_ms"], 1)
            view = public_session(db, now, False)
            for private in ("private-", "unit-reference", "unit-members", "unit-list"):
                self.assertNotIn(private, json.dumps([report, view]))
            later = now + timedelta(seconds=1)
            next_ = snapshot | dict(as_of=later.isoformat())
            with self.assertRaises(ValueError):
                ingest_session(db, next_ | dict(clock_samples=[]), permit, later)
            revised = permit["clock_policy"] | dict(tolerance_us=5000)
            with self.assertRaises(ValueError):
                ingest_session(db, next_, permit | dict(clock_policy=revised), later)
            ingest_session(db, next_, permit, later)
            with self.assertRaisesRegex(ValueError, "回拨"):
                ingest_session(db, snapshot, permit, now)
            report = status(db, now + timedelta(minutes=5), False)
            self.assertIsNone(report["coverage"]["market_covered_10m"])
            self.assertIn("过期", report["clock_state"])
            self.assertIn("回拨", public_session(db, now, False)["unavailable"])
