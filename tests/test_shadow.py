"""Fictional historical/daily envelopes and a disposable local owner. Never production."""

from contextlib import closing
from copy import deepcopy
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.test_workbench import fixture
from tianshu.archive import _transaction, save
from tianshu.study import save_study
from tianshu.owner import challenge, initialize
from tianshu.pipeline import _canonical, _fingerprint, _scheduled_closure, analyze
from tianshu.shadow import (capture_shadow, check_shadows, decide_shadow, propose_shadow, public_shadows,
                            shadow_target, verify_shadow)
from tianshu.web import _heads


def _run(mode, day, i):
    data, ref, permit = fixture(mode, day=day)
    permit["valid_until"] = "2027-12-30T15:00:00+08:00"
    stock, = data["evidence"]
    first = stock["entity_id"]
    quote, = data["observations"]
    second = "SZ:stock:990098"
    other = deepcopy(stock)
    other["entity_id"] = second
    other["factors"]["fundFlowScore"] = 0
    data["evidence"].append(other)
    twin = deepcopy(quote)
    twin["entity_id"] = twin["payload"]["entity_id"] = second
    data["observations"].append(twin)
    permit["master"]["securities"][second] = permit["master"]["securities"][first].copy()
    for packet, price, prior in ((quote, 100+i, 99+i), (twin, 100, 100)):
        packet["payload"].update(close_cny_unadjusted=price, reference_close_cny=prior)
        ref["closes"][packet["entity_id"]] = price
        ref["reference_closes"][packet["entity_id"]] = prior
    return analyze(data, ref, datetime.fromisoformat(ref["as_of"]), permit)


def _study(mode, first, count):
    days, runs, conditions = {}, [], []
    day = first
    while len(runs) < count + 2:
        days[day.isoformat()] = not _scheduled_closure(day)
        if days[day.isoformat()]:
            run = _run(mode, day.isoformat(), len(runs))
            runs.append(run)
            for row in run["rows"]:
                conditions.append(dict(entity_id=row["entity_id"], trade_date=day.isoformat(),
                    source="unit-local", evidence_ref="private-condition", known_at=run["as_of"],
                    trade_status="traded", corporate_action=False, limit="none", buyable=True, sellable=True))
        day += timedelta(days=1)
    spec = dict(mode=mode, start_date=runs[0]["trade_date"], end_date=runs[-3]["trade_date"], horizons=[2],
                calendar=dict(source="unit-local", evidence_ref="private-calendar", days=days,
                              known_at=runs[0]["as_of"]), conditions=conditions,
                costs=dict(buy_bps=1, sell_bps=1, slippage_bps=1, stress_bps=5),
                evaluation=dict(baseline="eligible", train_days=2, test_days=1, min_samples=1,
                                min_folds=2, correlation_pct=100, shift_points=1))
    now = datetime.fromisoformat(runs[-1]["as_of"])
    return runs, spec, now


def _store(db, spec, now):
    scope = dict(mode=spec["mode"], start_date=spec["start_date"], through_date=max(spec["calendar"]["days"]),
                 evidence_ref="private-study", sources=["unit-local"], local_analysis_and_archive=True,
                 valid_until=(now + timedelta(days=1)).isoformat())
    key, _, _ = save_study(db, spec, scope, now)
    return key


def _tamper(db, original, change):
    """Only for rejection tests. Change one frozen field, even updating the outer digest."""
    with closing(sqlite3.connect(db)) as con, con:
        mode, recorded, frozen = con.execute(
            "SELECT mode,recorded_at,frozen FROM study_reports WHERE id=?", (original,)).fetchone()
        report = json.loads(frozen)
        change(report)
        key = _fingerprint(report)
        con.execute("INSERT INTO study_reports VALUES(?,?,?,?,?)",
                    (key, mode, recorded, _canonical(report), key))
        return key


def _record(db, run):
    now = datetime.fromisoformat(run["as_of"])
    save(db, run, now)
    # Also exercise an identical second invocation of the transaction hook.
    with _transaction(db, now) as (con, instant):
        run_id, = con.execute("SELECT id FROM runs WHERE trade_date=?", (run["trade_date"],)).fetchone()
        capture_shadow(con, run_id, run, instant)
        capture_shadow(con, run_id, run, instant)


class ShadowTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "isolated.sqlite"
        runs, self.base, self.now = _study("historical", date(2026, 1, 5), 6)
        for run in runs:
            _record(self.db, run)
        self.report = _store(self.db, self.base, self.now)
        self.key = propose_shadow(self.db, self.report, "原规则", "质量", 2, self.now)

    def test_only_forward_daily_and_explicit_owner_approval_then_rollback(self):
        runs, report, now = _study("daily", date(2026, 1, 19), 60)
        for run in runs:
            _record(self.db, run)
        record, = public_shadows(self.db, now, False)
        self.assertEqual(record["days"], 62)
        self.assertFalse(record["ready"])
        key = _store(self.db, report, now)
        verify_shadow(self.db, self.key, key, now)
        ready, = public_shadows(self.db, now, False)
        self.assertEqual((ready["verified_days"], ready["ready"], ready["active"]), (60, True, False))
        self.assertEqual(public_shadows(self.db, now, True), [])
        # A correction can leave a previously verified report readable but
        # no longer reproducible. Neither side may rely on the old ready flag.
        for mode in ("historical", "daily"):
            def failed_replay(con, report, recorded):
                if report["spec"]["mode"] == mode:
                    raise ValueError("旧报告无法复现")

            with self.subTest(mode=mode), patch("tianshu.shadow.reproduce_study", side_effect=failed_replay):
                stale, = public_shadows(self.db, now, False)
                self.assertEqual((stale["ready"], stale["active"], stale["state"]), (False, False, "复验待核"))
                with self.assertRaisesRegex(ValueError, "无法复现"):
                    verify_shadow(self.db, self.key, key, now)
                with self.assertRaisesRegex(ValueError, "无法复现"):
                    shadow_target(self.db, self.key, "shadow_approve", now)
                with patch("tianshu.owner.consume_confirmation") as consume:
                    with self.assertRaisesRegex(ValueError, "无法复现"):
                        decide_shadow(self.db, self.key, "shadow_approve", "unused", now)
                    consume.assert_not_called()
                self.assertTrue(shadow_target(self.db, self.key, "shadow_reject", now))
        self.assertEqual(public_shadows(self.db, now, False), [ready])
        password = secrets.token_urlsafe(24)
        initialize(self.db, password, now)
        action = "shadow_approve"
        target = shadow_target(self.db, self.key, action, now)
        with self.assertRaises(ValueError):
            decide_shadow(self.db, self.key, action, "approve", now)
        code = challenge(self.db, password, action, target, now)
        decide_shadow(self.db, self.key, action, code, now)
        self.assertTrue(public_shadows(self.db, now, False)[0]["active"])
        with self.assertRaises(ValueError):
            decide_shadow(self.db, self.key, action, code, now)
        action = "shadow_rollback"
        target = shadow_target(self.db, self.key, action, now)
        decide_shadow(self.db, self.key, action, challenge(self.db, password, action, target, now), now)
        record, = public_shadows(self.db, now, False)
        self.assertEqual((record["state"], record["active"], len(record["decisions"])), ("已回退", False, 2))
        self.assertNotIn("private-", json.dumps(record))
        with closing(sqlite3.connect(self.db)) as con:
            check_shadows(con)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM runs WHERE mode='daily'").fetchone(), (62,))
            con.execute("DELETE FROM shadow_events WHERE seq=(SELECT MAX(seq) FROM shadow_events)")
            with self.assertRaises(ValueError):
                check_shadows(con)

    def test_other_stock_cannot_cover_a_late_holding_batch(self):
        runs, report, now = _study("daily", date(2026, 1, 19), 60)
        for run in runs:
            at = datetime.fromisoformat(run["as_of"])
            if run is runs[-2]:
                # Only a third stock was frozen on time. The two stocks in the
                # study arrived after expiry, before the next day's close.
                parts = fixture("daily", day=run["trade_date"])
                data, ref, permit = json.loads(_canonical(parts).replace(
                    "SZ:stock:990099", "SZ:stock:990097").replace("test-only", "other-batch"))
                permit["valid_until"] = "2027-12-30T15:00:00+08:00"
                save(self.db, analyze(data, ref, at, permit), at)
                at = datetime.fromisoformat(run["expires_at"])
            save(self.db, run, at)
        key = _store(self.db, report, now)
        verify_shadow(self.db, self.key, key, now)
        view, = public_shadows(self.db, now, False)
        self.assertEqual((view["days"], view["verified_days"]), (62, 60))
        self.assertFalse(view["ready"])
        self.assertTrue(any("同股按时前向留档" in failure for failure in view["failures"]))
        with self.assertRaises(ValueError):
            shadow_target(self.db, self.key, "shadow_approve", now)

    def test_interrupted_research_does_not_discard_daily_or_gain_credit(self):
        run = _run("daily", "2026-01-19", 0)
        now = datetime.fromisoformat(run["as_of"])
        with patch("tianshu.shadow.capture_shadow", side_effect=ValueError("候选验证中断")):
            save(self.db, run, now)
        save(self.db, run, now)
        record, = public_shadows(self.db, now, False)
        self.assertEqual(record["days"], 0)
        self.assertTrue(any("中断" in failure for failure in record["failures"]))
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM runs WHERE mode='daily'").fetchone(), (1,))

    def test_rejection_and_no_history_or_calendar_day_credit(self):
        runs, _, now = _study("historical", date(2026, 1, 19), 6)
        for run in runs:
            _record(self.db, run)
        self.assertEqual(public_shadows(self.db, now, False)[0]["days"], 0)
        with self.assertRaises(ValueError):
            shadow_target(self.db, self.key, "shadow_approve", now)
        password = secrets.token_urlsafe(24)
        initialize(self.db, password, now)
        action = "shadow_reject"
        target = shadow_target(self.db, self.key, action, now)
        before = _heads(self.db, now)
        decide_shadow(self.db, self.key, action, challenge(self.db, password, action, target, now), now)
        self.assertEqual(public_shadows(self.db, now, False)[0]["state"], "已拒绝")
        after = _heads(self.db, now)
        self.assertNotEqual(before["shadow"], after["shadow"])
        self.assertEqual(after, dict(before, shadow=after["shadow"]))
        self.assertEqual(_heads(self.db, now - timedelta(seconds=1)), before)
        with self.assertRaises(ValueError):
            verify_shadow(self.db, self.key, self.report, now)

    def test_short_window_and_shifted_or_tampered_evidence(self):
        runs, report, now = _study("daily", date(2026, 1, 19), 6)
        for run in runs:
            _record(self.db, run)
        key = _store(self.db, report, now)
        verify_shadow(self.db, self.key, key, now)
        with self.assertRaises(ValueError):
            shadow_target(self.db, self.key, "shadow_approve", now + timedelta(days=120))
        changed = _tamper(self.db, key, lambda x: x["inputs"][0]["rows"][0].update(snapshot_id="other"))
        with self.assertRaises(ValueError):
            verify_shadow(self.db, self.key, changed, now)
        with self.assertRaises(ValueError):
            verify_shadow(self.db, self.key, self.report, now)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE study_reports SET frozen='{}' WHERE id=?", (key,))
        with self.assertRaises(ValueError):
            public_shadows(self.db, now, False)

    def test_no_unknown_predicate_demo_or_future_report(self):
        for which in ("factor", "demo", "future", "inflated"):
            key = self.report
            if which == "demo":
                key = _tamper(self.db, key, lambda r: r["spec"].update(mode="synthetic"))
            if which == "inflated":
                key = _tamper(self.db, key, lambda r: r["evaluation"]["factors"][0].update(gain_pct="1000"))
            if which == "future":
                key = _tamper(self.db, key, lambda r: r["outcomes"]["rows"][0].update(
                    known_at=(self.now + timedelta(days=1)).isoformat()))
            with self.subTest(which=which), self.assertRaises(ValueError):
                propose_shadow(self.db, key, "原规则", "未冻结" if which == "factor" else "质量", 2, self.now)


if __name__ == "__main__":
    unittest.main()
