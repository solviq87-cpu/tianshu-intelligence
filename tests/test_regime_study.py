"""Frozen, synthetic regimes and predeclared costs. No external data."""
from copy import deepcopy
from datetime import date, datetime, timedelta
from unittest import TestCase

from tests.test_evaluation import experiment
from tests.test_outcomes import outcome_fixture
from tianshu.evaluation import evaluate_factors
from tianshu.outcomes import evaluate_outcomes


def sample():
    originals, spec = experiment()
    template = spec["conditions"][:3]
    spec["conditions"] = []
    spec["calendar"]["days"] = {}
    spec["evaluation"].update(train_days=4, test_days=2)
    spec["costs"].update(buy_bps=3, sell_bps=8, slippage_bps=5)
    runs = []
    stamp = date.fromisoformat(spec["start_date"])
    prior = 100
    while len(runs) < 16:
        day = stamp.isoformat()
        opened = stamp.weekday() < 5
        spec["calendar"]["days"][day] = opened
        stamp += timedelta(days=1)
        if not opened:
            continue
        i = len(runs)
        at = day + "T15:05:00+08:00"
        run = deepcopy(originals[0])
        run.update(trade_date=day, as_of=at, regime=dict(regime="进攻" if i%4<2 else "防守", missing=[]))
        # The next close is the entry. Distinct exit prices on alternating pairs.
        price = 100 if i%2 else 103 if i%4==2 else 97
        for j, row in enumerate(run["rows"]):
            row.update(signal_id=f"s{i}-{j}", snapshot_id=f"p{i}-{j}", source_time=at, received_time=at)
            if not j:
                row.update(price=str(price), prior=str(prior))
            spec["conditions"].append(dict(template[j], trade_date=day, known_at=at))
        runs.append(run)
        prior = price
    spec["end_date"] = runs[-3]["trade_date"]
    return runs, spec, datetime.fromisoformat("2020-02-01T17:00:00+08:00")


def study(runs, spec, now):
    outcomes = evaluate_outcomes(runs, spec, now)
    reports = []
    formal = evaluate_factors(runs, outcomes, spec)
    assert evaluate_factors(runs, outcomes, spec, regime_report=reports) == formal
    assert sum(g["total"] for view in reports for g in view["groups"]) == outcomes["counts"]["total"]
    return reports


class MarketStudy(TestCase):
    def test_fixed_calendar_opposite_effects_and_duplicate(self):
        a, b, *rest = study(*sample())[0]["groups"]
        self.assertEqual([a["name"], b["name"]], ["进攻", "防守"])
        for g in (a, b):
            self.assertEqual((g["sampled_days"], g["folds"]), (2, 2))
            rule, inverse = g["factors"]
            self.assertEqual((rule["hits"], rule["controls"], rule["valid"]), (2, 2, 2))
            self.assertIn("训练窗相关性去重", inverse["failures"])
            self.assertIsNone(inverse["gain"])
            self.assertFalse(rule["failures"], rule)
            self.assertLess(float(rule["control"]), 0)
        self.assertGreater(float(a["factors"][0]["stress_gain"]), 0)
        self.assertLess(float(b["factors"][0]["gain"]), 0)
        self.assertTrue(all(not g["factors"] for g in rest))

    def test_missing_conflict_version_and_small_groups(self):
        runs, spec, now = sample()
        runs[8]["regime"]["missing"] = ["风险"]
        a, *_, unknown, conflict = study(runs, spec, now)[0]["groups"]
        self.assertEqual(unknown["total"], 3)
        self.assertIn("测试取样日缺唯一原判环境", a["factors"][0]["failures"])
        self.assertIsNone(a["factors"][0]["gain"])
        runs[8]["regime"]["missing"] = []
        other = deepcopy(runs[8])
        other["rows"] = [runs[8]["rows"].pop()]
        other["regime"]["regime"] = "趋势"
        result = study(runs+[other], spec, now)[0]
        self.assertEqual(result["groups"][-1]["total"], 3)
        self.assertIsNone(result["groups"][0]["factors"][0]["gain"])
        other["version"] = "v2"
        split = study(runs+[other], spec, now)
        self.assertEqual(len(split), 2)
        self.assertEqual(split[1]["groups"][2]["total"], 1)
        self.assertIsNone(split[1]["groups"][2]["factors"][0]["gain"])

    def test_cost_late_training_missing_evidence_and_pending(self):
        for case in ("cost", "late", "thin", "gap", "calendar", "pending"):
            runs, spec, now = sample()
            if case == "cost":
                spec["costs"]["stress_bps"] = None
            elif case == "late":
                runs[5]["verified_at"] = runs[6]["as_of"]
            elif case == "thin":
                spec["evaluation"]["min_samples"] = 2
            elif case == "gap":
                runs[6]["rows"][0]["rules"] = []
            else:
                spec["end_date"] = runs[-1]["trade_date"]
                if case == "pending":
                    now = datetime.fromisoformat(runs[-1]["as_of"])
            g = study(runs, spec, now)[0]["groups"][1]
            self.assertIsNone(g["factors"][0]["gain"], case)
            if case == "pending":
                self.assertGreater(g["pending"], 0)
            if case == "calendar":
                self.assertGreater(g["unknown"], 0)

    def test_closing_report_defers_only_calendar_tail(self):
        runs, spec, _ = sample()
        for r in runs:
            r["mode"] = "daily"
        spec.update(end_date=runs[-1]["trade_date"], mode="daily")
        report, = study(runs, spec, datetime.fromisoformat(runs[-1]["as_of"]))
        self.assertEqual(report["test_end"], runs[-3]["trade_date"])
        self.assertEqual(sum(g["pending"] for g in report["groups"]), 6)
        self.assertEqual(sum(g["sampled_days"] for g in report["groups"]), 4)
        self.assertGreater(float(report["groups"][0]["factors"][0]["gain"]), 0)
        # A failed settled date cannot move the grid or be replaced by another day.
        spec["conditions"][7*3]["buyable"] = False
        failed, = study(runs, spec, datetime.fromisoformat(runs[-1]["as_of"]))
        self.assertEqual(failed["test_end"], report["test_end"])
        self.assertIsNone(failed["groups"][1]["factors"][0]["gain"])

    def test_suspended_and_delisted_stay_in_denominator(self):
        for status in ("suspended", "delisted"):
            runs, spec, now = outcome_fixture()
            runs.pop()
            runs[0]["regime"] = dict(regime="中性", missing=[])
            spec.update(horizons=[2], evaluation=experiment()[1]["evaluation"])
            spec["conditions"][1].update(trade_status=status, limit=None, sellable=False, buyable=False)
            g = study(runs, spec, now)[0]["groups"][4]
            self.assertEqual((g["total"], g["blocked"], g["unknown"], g["delisted"]), (1,1,1,int(status=="delisted")))
