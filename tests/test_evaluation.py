"""Fabricated decisions and execution conditions for deterministic research only."""

from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
import json
import unittest

from tianshu.evaluation import evaluate_factors
from tianshu.outcomes import evaluate_outcomes


NOW = datetime.fromisoformat("2020-01-13T17:00:00+08:00")


def experiment():
    # Two original eligible groups and one originally blocked stock.
    days = [date(2020, 1, 2) + timedelta(days=i) for i in range(12)]
    calendar = {d.isoformat(): d.weekday() < 5 for d in days}
    sessions = [day for day, opened in calendar.items() if opened]
    settings = dict(baseline="eligible", train_days=2, test_days=1, min_folds=2,
                    min_samples=1, shift_points=1, correlation_pct=100)
    proof = dict(source="unit-local", evidence_ref="private-test")
    spec = dict(mode="synthetic", start_date=sessions[0], end_date=sessions[-3], horizons=[2],
                calendar=dict(proof, known_at="2020-01-01T15:00:00+08:00", days=calendar),
                costs=dict(buy_bps=0, sell_bps=0, slippage_bps=0, stress_bps=25),
                conditions=[], evaluation=settings)
    runs = []
    for i, day in enumerate(sessions):
        stamp = day + "T15:05:00+08:00"
        rows = []
        for j in range(3):
            entity = f"SZ:stock:00000{j}"
            spec["conditions"].append(dict(proof, trade_date=day, entity_id=entity, known_at=stamp,
                trade_status="traded", corporate_action=False, limit="none", buyable=True, sellable=True))
            hit = j == 0
            value = 100 + i if hit else 100
            rows.append(dict(entity_id=entity, name="虚构" + str(j), price=str(value),
                prior=str(value - int(hit)), status="eligible" if j < 2 else "blocked",
                source_time=stamp, received_time=stamp, signal_id=f"s{i}-{j}", snapshot_id=f"p{i}-{j}",
                rules=[dict(name="试验分组", hit=hit, score=55 if hit else 54, threshold=55)],
                patterns=[dict(group="研究", name="反向重复", hit=not hit)]))
        runs.append(dict(trade_date=day, mode="synthetic", version="test", as_of=stamp, rows=rows))
    return runs, spec


def evaluate(runs, spec):
    return evaluate_factors(runs, evaluate_outcomes(runs, spec, NOW), spec)


class EvaluationTests(unittest.TestCase):
    def test_measurement_coverage_does_not_treat_direction_or_veto_as_an_execution(self):
        runs, spec = experiment()
        baseline = evaluate(runs, spec)
        for row, value in zip(runs[0]["rows"], ("0", None, "-1")):
            row["research_values"] = [dict(name="有向价格路径效率", key="qlib_sumd20", value=value)]
        result = evaluate(runs, spec)
        self.assertNotEqual(result["digest"], baseline["digest"])
        self.assertEqual(result["factors"], baseline["factors"])
        day = result["daily"][0]
        self.assertEqual(day.pop("measurement_coverage"), [
            dict(name="有向价格路径效率", measured=2, mature=2, executable=1)])
        self.assertEqual(result["daily"], baseline["daily"])
        runs[0]["rows"][0]["research_values"] *= 2
        with self.assertRaisesRegex(ValueError, "重复"):
            evaluate(runs, spec)

    def test_isolation_deduplication_and_no_weight_change(self):
        runs, spec = experiment()
        original = deepcopy((runs, spec))
        report = evaluate(runs, spec)
        self.assertEqual((runs, spec), original)
        self.assertFalse(report["weights_changed"] or report["promoted"])
        self.assertNotIn("private-test", json.dumps(report, allow_nan=False))
        self.assertEqual(report, evaluate(list(reversed(runs)), spec))
        first = report["daily"][0]
        self.assertEqual((first["total"], first["eligible"], first["executable"]), (3, 2, 2))
        rule, inverse = report["factors"]
        self.assertEqual((rule["valid_folds"], rule["positive_folds"], rule["state"]), (2, 2, "可比较"))
        self.assertIsNotNone(rule["stress_gain_pct"])
        fold = rule["folds"][0]
        self.assertEqual((fold["train_end"], fold["test_start"], fold["purged"]),
                         ("2020-01-03", "2020-01-08", 2))
        self.assertEqual((fold["train_n"], fold["test_n"], fold["hits"]), (4, 2, 1))
        self.assertEqual(Decimal(fold["gain_pct"]), Decimal(fold["net_pct"]) / 2)
        self.assertLess(Decimal(fold["stress_pct"]), Decimal(fold["net_pct"]))
        self.assertEqual(Decimal(fold["without_pct"]), 0)
        self.assertEqual((fold["lower_n"], fold["upper_n"]), (2, 0))
        self.assertIsNone(fold["upper_pct"])
        self.assertIsNone(inverse["gain_pct"])
        self.assertEqual(inverse["folds"][0]["duplicate_of"], "原规则 · 试验分组")

    def test_no_lookahead_or_survivor_only_gain(self):
        for failure in ("late", "delisted", "no_stress", "samples", "missing", "late_calendar"):
            runs, spec = experiment()
            if failure == "late":
                runs[3]["verified_at"] = runs[4]["as_of"]
            if failure == "delisted":
                spec["conditions"][-2]["trade_status"] = "delisted"
            if failure == "no_stress":
                del spec["costs"]["stress_bps"]
            if failure == "samples":
                spec["evaluation"]["min_samples"] = 2
            if failure == "missing":
                runs[4]["rows"][0]["rules"] = []
            if failure == "late_calendar":
                spec["calendar"]["known_at"] = NOW.isoformat()
            with self.subTest(failure=failure):
                record = evaluate(runs, spec)["factors"][0]
                self.assertEqual(record["state"], "不可判定")
                self.assertIsNone(record["gain_pct"])
                self.assertTrue(record["failures"])
                self.assertEqual(len(record["folds"]), 2)

    def test_failed_group_kept_and_research_verdict_does_not_move_the_baseline(self):
        runs, spec = experiment()
        first = evaluate(runs, spec)
        for run in runs:
            for row in run["rows"]:
                row["patterns"][0]["hit"] = None
        second = evaluate(runs, spec)
        self.assertEqual(first["daily"], second["daily"])
        self.assertEqual(first["factors"][0], second["factors"][0])
        self.assertEqual(second["factors"][1]["observed"], 0)
        self.assertNotEqual(first["digest"], second["digest"])
        spec["horizons"] = [1, 2]
        report = evaluate(runs, spec)
        self.assertEqual({r["horizon"] for r in report["factors"]}, {1, 2})
        for row in report["factors"]:
            if row["horizon"] == 1:
                self.assertIsNone(row["gain_pct"])

    def test_no_default_threshold_and_no_relabelled_or_duplicate_signal(self):
        for failure in ("parameter", "duplicate", "snapshot", "missing", "horizon", "early"):
            runs, spec = experiment()
            labels = evaluate_outcomes(runs, spec, NOW)
            if failure == "parameter":
                del spec["evaluation"]["min_folds"]
            if failure == "duplicate":
                labels["rows"].append(labels["rows"][0])
            if failure == "snapshot":
                labels["rows"][0]["snapshot_id"] = "unrelated"
            if failure == "missing":
                labels["rows"].pop()
            if failure == "horizon":
                labels["rows"][0]["exit_date"] = runs[1]["trade_date"]
            if failure == "early":
                labels["rows"][0]["known_at"] = runs[0]["as_of"]
            with self.subTest(failure=failure), self.assertRaises(ValueError):
                evaluate_factors(runs, labels, spec)


if __name__ == "__main__":
    unittest.main()
