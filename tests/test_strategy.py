import json
import unittest
from datetime import date
from decimal import Decimal, localcontext

from contracts.daily_eligibility import SnapshotKey
from tianshu.strategy import evaluate


class DailyStrategyTests(unittest.TestCase):
    def setUp(self):
        self.key = SnapshotKey("SH:stock:000000", date(2020, 1, 2), "synthetic", "s1")
        self.factors = dict(
            trendScore=60, relativeStrengthScore=60, maAlignmentScore=55,
            breakoutScore=65, volumeScore=55, positionScore=50,
            fundFlowScore=55, liquidityScore=50, riskScore=45,
            oversoldScore=60, reversalScore=55,
        )
        self.market = dict(
            breadthScore=50, indexTrendScore=50, marketVolumeScore=50,
            riskScore=50, volatilityScore=50, sentimentScore=50,
        )

    def run_case(self, *, pct=Decimal(2), turnover=Decimal(2), factors=None, market=None):
        return evaluate(self.key, pct, turnover,
                        self.factors if factors is None else factors,
                        self.market if market is None else market)

    def test_inclusive_factor_bounds_and_serializable_evidence(self):
        ensemble, rows = self.run_case()
        self.assertEqual((ensemble.key, ensemble.version), (self.key, "1.0.0"))
        self.assertEqual([r["score"] for r in rows], [70, 65, 65, 60, 50])
        self.assertTrue(all(c.hit and c.adjusted == 100 for c in ensemble.components))
        self.assertEqual(json.loads(json.dumps(rows, allow_nan=False)), rows)
        self.assertIn("45 分，要求 ≤ 45 分", rows[3]["reasons"][2])
        self.assertIn("涨跌幅 2%", rows[1]["reasons"][0])
        self.assertNotIn("momentumScore", self.factors)

    def test_only_momentum_hits_and_non_hits_still_contribute(self):
        factors = dict.fromkeys(self.factors, 0) | {"positionScore": 50, "riskScore": 20}
        with localcontext() as context:
            context.prec = 3
            ensemble, rows = self.run_case(factors=factors)
        self.assertEqual([r["name"] for r in rows if r["hit"]], ["动量"])
        self.assertEqual([c.adjusted for c in ensemble.components],
                         [0, 100, Decimal("27.27"), 46, 0])

    def test_derived_and_direct_momentum(self):
        for turnover, score in [("0", 50), ("1.99", 50), ("2", 65), ("20", 65), ("20.01", 50)]:
            with self.subTest(turnover=turnover):
                _, rows = self.run_case(turnover=Decimal(turnover))
                self.assertEqual(rows[1]["score"], score)
                self.assertTrue(rows[1]["hit"])
        direct = self.factors | dict(momentumScore=0, closeStrengthScore=0, turnoverQualityScore=0)
        ensemble, rows = self.run_case(factors=direct)
        self.assertEqual(rows[1]["score"], 0)
        self.assertFalse(ensemble.components[1].hit)
        self.assertIsNone(self.run_case(factors=direct, turnover=None)[0])
        self.assertIsNone(self.run_case(factors=direct | {"momentumScore": False})[0])

    def test_partial_inputs_never_form_an_ensemble(self):
        for factors, market in [(None, self.market), (self.factors, None)]:
            self.assertIsNone(evaluate(self.key, Decimal(2), Decimal(2), factors, market)[0])
        for group in ("factors", "market"):
            source = getattr(self, group)
            for field in source:
                with self.subTest(group=group, field=field):
                    incomplete = source.copy()
                    del incomplete[field]
                    ensemble, rows = self.run_case(**{group: incomplete})
                    self.assertIsNone(ensemble)
                    self.assertEqual(len(rows), 4 if group == "factors" else 5)
        for value in [None, False, Decimal("NaN"), Decimal("Infinity"), -1, 101]:
            with self.subTest(value=value):
                self.assertIsNone(self.run_case(factors=self.factors | {"riskScore": value})[0])
                self.assertIsNone(self.run_case(market=self.market | {"riskScore": value})[0])
        ensemble, rows = self.run_case(turnover=None)
        self.assertIsNone(ensemble)
        self.assertNotIn("动量", [r["name"] for r in rows])

    def test_measured_amount_and_volume_follow_original_bands(self):
        factors = {k: v for k, v in self.factors.items()
                   if k not in ("liquidityScore", "volumeScore", "breakoutScore")}
        factors["relativeStrengthScore"] = 75
        for amount, ratio, liquidity, volume, hit in [
            (0, 0, 0, 0, False),
            (4_999_999, Decimal("1.375"), 30, 55, False),
            (5_000_000, Decimal("1.4"), 30, 56, False),
            (9_999_999, Decimal("1.5"), 30, 60, True),
            (10_000_000, 2, 60, 80, True),
            (49_999_999, Decimal("2.5"), 60, 100, True),
            (50_000_000, 4, 80, 100, True),
        ]:
            with self.subTest(amount=amount, ratio=ratio):
                ensemble, rules = evaluate(self.key, 2, 3, factors, self.market,
                                           amount_cny=amount, volume_ratio=ratio)
                self.assertIsNotNone(ensemble)
                self.assertEqual(rules[2]["hit"], hit)
                self.assertIn(f"量能确认 {volume} 分", rules[2]["reasons"][1])
                self.assertIn(f"流动性 {liquidity} 分", rules[3]["reasons"][1])
        self.assertNotIn("volumeScore", factors)
        _, rules = evaluate(self.key, 2, 3, factors, self.market, amount_cny=50_000_000,
                            volume_ratio=Decimal("1.4" + "9" * 45))
        self.assertFalse(rules[2]["hit"])
        self.assertIn("略低于65", rules[2]["reasons"][0])

    def test_scores_do_not_hide_missing_evidence_or_replace_measured_zero(self):
        direct = self.factors | dict(volumeScore=0, breakoutScore=0, liquidityScore=0)
        _, rows = evaluate(self.key, 2, 3, direct, self.market, amount_cny=50_000_000, volume_ratio=4)
        self.assertEqual(rows[2]["score"], 15)
        self.assertIn("流动性 0 分", rows[3]["reasons"][1])
        partial = {k: v for k, v in direct.items() if k not in ("breakoutScore", "volumeScore")}
        ensemble, rules = evaluate(self.key, 2, 3, partial, self.market, volume_ratio=None)
        self.assertIsNone(ensemble)
        self.assertNotIn("突破", [r["name"] for r in rules])
        for bad in (False, Decimal("NaN"), Decimal("1e-500000"), -1, "1.50", "30%"):
            for values in (partial, direct):
                with self.subTest(ratio=bad), self.assertRaisesRegex(ValueError, "量比"):
                    evaluate(self.key, 2, 3, values, self.market, volume_ratio=bad)
        for score in (60, 59, 0, True):
            ensemble, rules = evaluate(self.key, 2, 3, partial | {"volumeScore": score},
                                       self.market, volume_ratio=Decimal("1.5"))
            self.assertEqual(ensemble is not None, score == 60)
            if ensemble:
                self.assertIn("量比 1.5 折算一致", rules[2]["reasons"][1])
        for patch in ({"trendScore": None}, {"relativeStrengthScore": -1},
                      {"volumeScore": None}, {"breakoutScore": False}, {"liquidityScore": None}):
            with self.subTest(patch=patch):
                self.assertIsNone(evaluate(self.key, 2, 3, partial | patch, self.market,
                                           volume_ratio=3, amount_cny=50_000_000)[0])

    def test_market_adjustment_caps_and_thresholds(self):
        # Attack exactly 66, then defense exactly 60. Hits precede market scaling.
        strong = dict.fromkeys(self.market, 75) | {"riskScore": 0}
        weak = self.market | dict(breadthScore=40, riskScore=60, volatilityScore=60)
        for market, expected in [(strong, [100, 100, 100, 90, 100]), (weak, [65, 55, 45, 100, 100])]:
            with self.subTest(market=market):
                ensemble, _ = self.run_case(market=market)
                self.assertEqual([c.adjusted for c in ensemble.components], expected)
                self.assertTrue(all(c.hit for c in ensemble.components))
        for patch, expected in [
            (dict(breadthScore=52, indexTrendScore=60), "41.67"),
            (dict(volatilityScore=65, indexTrendScore=49), "72.22"),
        ]:
            with self.subTest(patch=patch):
                ensemble, _ = self.run_case(market=self.market | patch,
                                            factors=self.factors | {"reversalScore": 0})
                self.assertEqual(ensemble.components[4].adjusted, Decimal(expected))
                self.assertFalse(ensemble.components[4].hit)
