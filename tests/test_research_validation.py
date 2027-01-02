import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from tianshu.research_validation import CHECKS, attempt, coverage, evidence, _evaluate


class Validation(unittest.TestCase):
    def setUp(self):
        days = [f"2026-01-{n:02d}" for n in range(1, 19)]
        self.plan = dict(calendar=days, validation=days[6], holdout=days[12], bars=2,
                         baseline="old", formula="new", params={"n": 5}, version="1",
                         universe="frozen", cost_model="paired", metric="equal_day_paired_net")
        self.rows = [dict(day=a, end=b, code=code, formula="new", params={"n": 5},
                          baseline="old", gross=3, base_gross=1, cost=2, base_cost=1,
                          **dict.fromkeys(CHECKS, True))
                     for a, b in zip(days, days[2:]) for code in ("A", "B")]

    def test_purge_boundary_same_day_and_overlaps(self):
        out = _evaluate(self.plan, self.rows, 3)
        self.assertEqual(out["purged"], 8)
        for phase in ("train", "validation", "holdout"):
            self.assertEqual(out[phase], dict(dates=4, disjoint=2, net_gain=1, positive=2, volatility=0))
        self.assertEqual(out["adjusted_sign_p"], 1)
        self.assertTrue(out["research_only"])

    def test_equivalent_windows_and_missing_loser(self):
        self.assertEqual(evidence(dict(GT38=-2,WQ23=-2,TA_ROC=-10,TA_ROCP=-.1,
                                       TA_ROCR=.9,TA_ROCR100=90)),2)
        with self.assertRaises(ValueError):
            evidence(dict(TA_ROC=10,TA_ROCR=.9))
        roster = {r["day"]:["A","B"] for r in self.rows}
        plan = self.plan | dict(daily_members=roster)
        self.assertTrue(_evaluate(plan,self.rows,1)["roster_verified"])
        with self.assertRaises(ValueError):
            _evaluate(plan,self.rows[:-1],1)
        self.assertFalse(_evaluate(self.plan,self.rows[:-1],1)["roster_verified"])

    def test_counterexamples(self):
        for change in [dict(params={}), dict(cost=None), dict(end="2026-01-04"),
                       *[{k: False} for k in CHECKS]]:
            with self.assertRaises(ValueError):
                _evaluate(self.plan, [self.rows[0] | change]+self.rows[1:], 1)
        for rows in (self.rows[2:], self.rows+self.rows[:1]):
            with self.assertRaises(ValueError):
                _evaluate(self.plan, rows, 1)

    def test_consumed_even_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp, patch("tianshu.research_validation.datetime") as clock:
            log = Path(tmp)/"attempts"
            clock.now.return_value = datetime(2025, 1, 1)
            key = attempt(log, self.plan)
            with self.assertRaises(ValueError):
                attempt(log, key, lambda: self.rows)
            clock.now.return_value = datetime(2026, 2, 1)
            with self.assertRaises(ValueError):
                attempt(log, key, lambda: [])
            with self.assertRaises(ValueError):
                attempt(log, key, lambda: self.rows)
            with self.assertRaises(ValueError):
                attempt(log, self.plan | dict(params={"n": 7}))
            self.assertEqual([json.loads(line)["event"] for line in log.read_text().splitlines()],
                             ["attempt", "frozen", "consumed", "failed", "attempt", "failed"])

    def test_aliases_and_dates(self):
        self.assertEqual(evidence(dict(GT139=1, WQ6=1, GT126=2, TA_TYPPRICE=2)), 2)
        with self.assertRaises(ValueError):
            evidence(dict(WQ6=1, GT139=2))
        reviews = [dict(day=r["day"], followup=[dict(bars=5, state="日期已对齐", end=r["end"])])
                   for r in self.rows]
        self.assertEqual(coverage(reviews)[1], dict(bars=5, dates=16, disjoint=6))

    def test_frozen_percentage_path_after_fees(self):
        meta = dict(return_unit="percent", universe="frozen", cost_model="paired", version="1")
        plan = self.plan | meta
        rows = [r | meta for r in self.rows]
        for r in rows:
            if r["day"] == plan["calendar"][15]:
                r["gross"] = -8
        path = _evaluate(plan, rows, 2)["holdout"]["path"]
        self.assertAlmostEqual(path["candidate"]["max_drawdown_pct"], 10)
        self.assertAlmostEqual(path["baseline"]["max_drawdown_pct"], 0)
        self.assertAlmostEqual(path["candidate"]["compounded_pct"], -9.1)
        self.assertTrue(path["turned_negative"])
        rows[-1]["cost_model"] = "different"
        with self.assertRaises(ValueError):
            _evaluate(plan, rows, 2)
