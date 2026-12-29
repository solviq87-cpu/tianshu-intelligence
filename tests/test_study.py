"""Join fabricated local records through the same archive and research path."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tests.test_events import event_fixture
from tests.test_workbench import fixture
from tianshu.archive import backup, list_runs, save
from tianshu.events import ingest_events
from tianshu.pipeline import analyze
from tianshu.study import public_studies, save_study


def study_fixture():
    batches = []
    start = "2020-01-02"
    days = {f"2020-01-0{i}": i not in (4, 5) for i in range(2, 7)}
    proof = dict(source="unit-local", evidence_ref="private-condition")
    conditions = []
    for day, prior, price in ((start, 99, 100), ("2020-01-03", 100, 100), ("2020-01-06", 100, 105)):
        data, ref, permit = fixture(day=day)
        q, = data["observations"]
        entity = q["entity_id"]
        q["payload"].update(reference_close_cny=prior, close_cny_unadjusted=price)
        ref["closes"][entity] = price
        ref["reference_closes"][entity] = prior
        batches.append((data, ref, permit))
        if day != start:
            conditions.append(dict(proof, entity_id=entity, trade_date=day, known_at=ref["as_of"],
                                   corporate_action=False, limit="none", trade_status="traded",
                                   buyable=True, sellable=True))
    spec = dict(mode="historical", start_date=start, end_date=start, horizons=[1, 2, 3],
                calendar=dict(proof, known_at=batches[0][1]["as_of"], days=days), conditions=conditions,
                costs=dict(buy_bps=3, sell_bps=8, slippage_bps=5, stress_bps=10),
                evaluation=dict(train_days=2, test_days=1, min_samples=1, min_folds=2,
                                shift_points=2, correlation_pct=90, baseline="eligible"))
    grant = dict(mode="historical", start_date=start, through_date=max(days), sources=["unit-local"],
                 evidence_ref="private-test-scope", valid_until=permit["valid_until"],
                 local_analysis_and_archive=True)
    return batches, spec, grant


class StudyTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "trial.db"
        batches, self.spec, self.grant = study_fixture()
        self.now = datetime.fromisoformat("2020-01-06T16:00:00+08:00")
        for data, ref, permit in batches:
            save(self.db, analyze(data, ref, self.now, permit), self.now)

    def test_frozen_input_join_reuse_event_cutoff_and_backup(self):
        before = list_runs(self.db, self.now)
        self.spec["costs"]["buy_bps"] = Decimal("3.10")
        key, created, counts = save_study(self.db, self.spec, self.grant, self.now)
        self.assertTrue(created)
        self.assertEqual((counts["simulated"], counts["mature"]), (1, 2))
        self.assertEqual(save_study(self.db, self.spec, self.grant, self.now), (key, False, counts))
        self.assertEqual(len(public_studies(self.db, self.now, False)), 1)
        self.assertFalse(public_studies(self.db, self.now, True))
        self.assertFalse(public_studies(self.db, self.now-timedelta(seconds=1), False))
        view = public_studies(self.db, self.now, False, key)
        self.assertNotIn("private-", json.dumps(view))
        self.assertEqual(view["costs"]["buy_bps"], "3.10")
        self.assertTrue(any(f["group"] != "原规则" for f in view["evaluation"]["factors"]))
        self.assertTrue(all(f["state"] == "不可判定" for f in view["evaluation"]["factors"]))
        self.assertEqual(view["outcomes"]["rows"][1]["entry_price"], "100")
        event, grant = event_fixture(before[-1])
        ingest_events(self.db, event, grant, self.now)
        other, _, revised = save_study(self.db, self.spec, self.grant, self.now)
        self.assertNotEqual(other, key)
        self.assertEqual(revised["simulated"], 0)
        report = public_studies(self.db, self.now, False, other)
        self.assertTrue(report["outcomes"]["rows"][1]["entry_interrupted"])
        self.assertEqual(view, public_studies(self.db, self.now, False, key))
        self.assertEqual(before, list_runs(self.db, self.now))
        restored = self.db.with_suffix(".restored")
        backup(self.db, restored)
        self.assertEqual(view, public_studies(restored, self.now, False, key))
        with sqlite3.connect(restored) as con:
            con.execute("UPDATE study_reports SET digest='bad'")
        with self.assertRaises(ValueError):
            backup(restored, self.db.with_suffix(".rejected"))

    def test_unauthorized_data_and_future_analysis_never_write_a_report(self):
        for edit in ({"mode": "daily"}, {"sources": []}, {"through_date": "2020-01-03"},
                     {"valid_until": self.now.isoformat()}, {"local_analysis_and_archive": False}):
            with self.assertRaises(ValueError):
                save_study(self.db, self.spec, self.grant | edit, self.now)
        with self.assertRaises(ValueError):
            save_study(self.db, self.spec | {"end_date": "2020-01-07"}, self.grant, self.now)
        self.assertEqual(public_studies(self.db, self.now, False), [])
