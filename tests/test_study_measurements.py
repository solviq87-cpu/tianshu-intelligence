"""Synthetic continuous observations follow frozen decisions, never rescore them."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.test_evaluation import evaluate, experiment
from tests.test_pool_input import NOW, record, score_packet
from tests.test_study import study_fixture
from tianshu.archive import save
from tianshu.evaluation import evaluate_factors
from tianshu.outcomes import evaluate_outcomes
from tianshu.pipeline import analyze
from tianshu.study import _read, public_studies, reproduce_study, save_study


def rolling_study(case, *, closing=False, legacy=False):
    runs, spec = experiment()
    for date in ("2020-01-14", "2020-01-15", "2020-01-16"):
        n = len(runs)
        at = date + "T15:05:00+08:00"
        run = deepcopy(runs[-1])
        run.update(trade_date=date, as_of=at)
        spec["calendar"]["days"][date] = True
        for j, row in enumerate(run["rows"]):
            row.update(signal_id=f"s{n}-{j}", snapshot_id=f"p{n}-{j}", source_time=at, received_time=at)
            if j == 0:
                row.update(price=str(100+n), prior=str(99+n))
            spec["conditions"].append(dict(spec["conditions"][j], trade_date=date, known_at=at))
        runs.append(run)
    spec.update(end_date=runs[-3]["trade_date"], horizons=[2, 3])
    for i, run in enumerate(runs):
        for j, row in enumerate(run["rows"]):
            row["measurement_basis"] = "pool"
            row["research_values"] = [
                dict(key="a", name="合成甲", version="one", value=1-j if i in (4, 8) else j),
                dict(key="b", name="合成乙", version="one", value=1-j)]
    if case == "gap":
        runs[5]["rows"][0]["research_values"][0]["value"] = None
    elif case == "pool":
        for row in runs[5]["rows"]:
            row["measurement_basis"] = "other"
    elif case == "definition":
        for row in runs[6]["rows"]:
            row["research_values"][0]["version"] = "two"
    elif case == "late":
        runs[2]["verified_at"] = runs[4]["as_of"]
    elif case == "minimum":
        spec["evaluation"]["min_folds"] = 4
    elif case == "empty_train":
        for run in runs[:2]:
            for row in run["rows"]:
                row["status"] = "blocked"
    elif case == "incomplete":
        spec["evaluation"]["test_days"] = 2
    elif case == "cost":
        spec["costs"]["stress_bps"] = None
    elif case == "condition":
        spec["conditions"].pop(6*3)
    if closing:
        spec.update(mode="daily", end_date=runs[-1]["trade_date"])
        for run in runs:
            run["mode"] = "daily"
    now = datetime.fromisoformat("2020-01-16T17:00:00+08:00")
    outcomes = evaluate_outcomes(runs, spec, now)
    return evaluate_factors(runs, outcomes, spec, legacy_windows=legacy)


class StudyMeasurementTests(TestCase):
    def test_closing_report_keeps_pending_decisions_without_losing_elapsed_test_windows(self):
        current = rolling_study("complete", closing=True)
        old = rolling_study("complete", closing=True, legacy=True)
        fixed = rolling_study("complete")
        self.assertEqual(current["daily"], old["daily"])
        self.assertEqual(sum(d["pending"] for d in current["daily"]), 15)
        self.assertNotEqual(current["digest"], old["digest"])
        self.assertNotIn("window_basis", old)
        short, longer = current["measurement_stability"]
        self.assertEqual((short["test_end"], short["last_date"], short["deferred_days"]),
                         ("2020-01-14", "2020-01-16", 2))
        self.assertEqual(short["measures"], fixed["measurement_stability"][0]["measures"])
        self.assertTrue(short["measures"] and longer["failures"] and not longer["measures"])
        self.assertTrue(old["measurement_stability"][0]["failures"])
        for new, prior in zip(current["factors"], old["factors"], strict=True):
            self.assertEqual({k: v for k, v in new.items() if k != "completed"}, prior)
        factor = current["factors"][0]
        self.assertEqual((factor["state"], factor["gain_pct"]), ("不可判定", None))
        for metric in ("gain_pct", "stress_gain_pct"):
            self.assertIsNotNone(factor["completed"][metric])
            self.assertEqual(factor["completed"][metric], fixed["factors"][0][metric])
        multi = rolling_study("incomplete", closing=True)["measurement_stability"][0]
        self.assertEqual((multi["test_days"], multi["test_end"], multi["deferred_days"]),
                         (4, "2020-01-13", 3))
        for case in ("condition", "cost", "late", "empty_train"):
            with self.subTest(case=case):
                result = rolling_study(case, closing=True)
                self.assertTrue(result["measurement_stability"][0]["failures"])
                closed = result["factors"][0]["completed"]
                self.assertEqual(closed["windows"], 5)
                self.assertIsNone(closed["gain_pct"])

    def test_icir_uses_fixed_nonoverlapping_out_of_sample_dates_and_sample_deviation(self):
        report = rolling_study("complete")
        short, longer = report["measurement_stability"]
        self.assertEqual((short["horizon"], short["test_days"], short["sampled_days"],
                          short["sampled_windows"]), (2, 5, 3, 3))
        self.assertFalse(short["failures"])
        self.assertTrue(longer["failures"] and not longer["measures"])
        varying, constant = short["measures"]
        # The five daily ICs are +1, -1, -1, -1, +1. Only dates 1, 3, 5
        # have disjoint trading intervals on the predeclared two-day grid.
        for field in ("net", "stress"):
            self.assertAlmostEqual(float(varying[field]["mean"]), 1/3)
            self.assertAlmostEqual(float(varying[field]["stdev"]), (4/3)**0.5)
            self.assertAlmostEqual(float(varying[field]["icir"]), 1/12**0.5)
            self.assertEqual(constant[field], dict(mean="1", stdev="0", icir=None))
        for case in ("gap", "pool", "definition", "late", "minimum", "incomplete", "empty_train"):
            with self.subTest(case=case):
                first, _ = rolling_study(case)["measurement_stability"]
                if case in ("gap", "pool", "definition"):
                    item = first["measures"][0]
                    self.assertTrue(item["reason"])
                    self.assertIsNone(item["net"])
                    self.assertIsNone(item["stress"])
                else:
                    self.assertTrue(first["failures"] and not first["measures"])

    def test_archived_scores_use_midrank_and_executable_returns_only(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = Path(folder.name) / "samples.db"
        batches, spec, grant = study_fixture()
        entities = [f"SZ:stock:99009{i}" for i in (9, 8, 7, 6)]
        spec["conditions"] = [dict(c, entity_id=t) for c in spec["conditions"] for t in entities]
        spec["horizons"] = [2, 3]
        for n, (source, _, _) in enumerate(batches):
            data, ref, permit = record(source["market"]["trade_date"])
            stock, quote = data["evidence"].pop(), data["observations"].pop()
            master = permit["master"]["securities"]
            data["market"]["breadth"]["payload"].update(
                universe_size=4, qualified_observed=4, qualified_up=4 if n == 2 else 0,
                qualified_flat=0 if n == 2 else 4)
            for i, entity in enumerate(entities):
                price = Decimal(101 + i) / 10 if n == 2 else 10
                s, q = deepcopy(stock), deepcopy(quote)
                s["name"] = f"合成{i}"
                q["entity_id"] = q["payload"]["entity_id"] = entity
                s["entity_id"] = s["bar"]["entity_id"] = s["bar"]["payload"]["entity_id"] = entity
                q["payload"]["close_cny_unadjusted"] = ref["closes"][entity] = s["bar"]["payload"]["close"] = price
                ref["reference_closes"][entity] = 10
                master[entity] = dict(master[entities[0]], name=s["name"])
                if i == 3:
                    s["factors"]["riskScore"] = 85
                if not n:
                    s["research"] = [
                        score_packet(s, "sectorHeatScore", (0, 0, 90, 10)[i]),
                        score_packet(s, "leaderStrengthScore", 100 - 10*i),
                        score_packet(s, "auctionQualityScore", 60),
                        score_packet(s, "sealQualityScore", 10*i, "14:52:59.999" if i == 1 else "14:53:00")]
                data["evidence"].append(s)
                data["observations"].append(q)
            save(db, analyze(data, ref, NOW, permit), NOW)
        grant["valid_until"] = permit["valid_until"]
        key, _, _ = save_study(db, spec, grant, NOW)
        report = public_studies(db, NOW, False, key)["evaluation"]
        day, incomplete = report["daily"]
        self.assertEqual((day["total"], day["mature"], day["eligible"], day["executable"]), (4, 4, 3, 3))
        by_name = {r["name"]: r for r in day["measurement_coverage"]}
        self.assertEqual(len(by_name), 15)
        heat = by_name["扩展 · 板块热度"]
        self.assertEqual((heat["measured"], heat["mature"], heat["executable"]), (4, 4, 3))
        # Ranks [1.5, 1.5, 3] versus [1, 2, 3], excluding the vetoed fourth security.
        for metric in ("rank_ic", "stress_rank_ic"):
            self.assertAlmostEqual(float(heat[metric]), 3**0.5/2)
            self.assertEqual(by_name["扩展 · 龙头辨识度"][metric], "-1")
            self.assertIsNone(by_name["扩展 · 竞价质量"][metric])
            self.assertIsNone(by_name["扩展 · 封板质量"].get(metric))
            self.assertTrue(all(r.get(metric) is None for r in incomplete["measurement_coverage"]))
        self.assertEqual(by_name["扩展 · 封板质量"]["executable"], 2)
        self.assertEqual(by_name["扩展 · 资金持续性"]["measured"], 0)
        self.assertFalse(report["weights_changed"] or report["promoted"])
        self.assertFalse(any(f["name"] in by_name for f in report["factors"]))
        with sqlite3.connect(db) as con:
            row = con.execute("SELECT id,mode,recorded_at,frozen,digest FROM study_reports").fetchone()
            reproduce_study(con, _read(con, row), row[2])

    def test_public_measurements_do_not_mix_or_drop_original_selections(self):
        for case in ("complete", "no_stress", "blocked", "minimum", "basis", "clock", "flat"):
            with self.subTest(case=case):
                runs, spec = experiment()
                for row, value in zip(runs[0]["rows"], ("0", "1", "-1")):
                    row["research_values"] = [dict(name="有向价格路径效率", key="qlib_sumd20", value=value)]
                    row["measurement_basis"] = "frozen"
                if case == "no_stress":
                    spec["costs"]["stress_bps"] = None
                elif case == "blocked":
                    spec["conditions"][3]["buyable"] = False
                elif case == "minimum":
                    spec["evaluation"]["min_samples"] = 3
                elif case == "basis":
                    runs[0]["rows"][0]["measurement_basis"] = "other"
                elif case == "clock":
                    runs.append(dict(runs[0], rows=[runs[0]["rows"].pop(0)],
                                     as_of=runs[0]["trade_date"] + "T15:06:00+08:00"))
                elif case == "flat":
                    runs[2]["rows"][0]["price"] = runs[1]["rows"][0]["price"]
                item, = evaluate(runs, spec)["daily"][0]["measurement_coverage"]
                self.assertEqual(item.get("rank_ic"), "-1" if case in ("complete", "no_stress") else None)
                self.assertEqual(item.get("stress_rank_ic"), "-1" if case == "complete" else None)
