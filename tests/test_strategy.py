import json
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction

from contracts.daily_eligibility import SnapshotKey
from tianshu.research_rules import _prior_setup, _technical, research
from tianshu.strategy import evaluate, market_regime, observed_volume_ratio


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

    def test_exact_attack_boundary_does_not_lose_a_hundredth_to_float_rounding(self):
        from tests.test_workbench import AS_OF, fixture
        from tianshu.pipeline import analyze
        market = dict(breadthScore=40, indexTrendScore=86, marketVolumeScore=97,
                      riskScore=4, volatilityScore=50, sentimentScore=98)
        profile = market_regime(market)
        self.assertEqual((profile["regime"], profile["attack"], profile["defense"]), ("进攻", "66.00", "31.80"))
        for case, expected, total in ((market, "eligible", "45.51"), (self.market, "no_match", "39.20")):
            data, ref, permit = fixture()
            data["market"]["scores"] = case
            data["evidence"][0]["factors"] = self.factors | dict(
                momentumScore=60, closeStrengthScore=54, turnoverQualityScore=49, volumeScore=54,
                positionScore=49, fundFlowScore=54, liquidityScore=49, riskScore=46,
                oversoldScore=59, reversalScore=54)
            row, = analyze(data, ref, AS_OF, permit)["rows"]
            self.assertEqual([r["score"] for r in row["rules"]], [70, 30, 30, 0, 0])
            self.assertEqual(row["status"], expected)
            self.assertIn(total, row["reasons"][0])

    def test_breadth_and_raw_price_volume_alone_never_complete_a_strategy_pack(self):
        gaps = []
        ensemble, rows = evaluate(self.key, 4, 5, {}, {"breadthScore": 65},
                                  amount_cny=500_000_000, volume_ratio=2, gaps=gaps)
        self.assertIsNone(ensemble)
        self.assertEqual([(r["name"], r["score"]) for r in rows], [("动量", 65)])
        self.assertIn("相对强度", "".join(gaps))
        self.assertIn("个股风险", "".join(gaps))

    def test_market_projection_uses_unrounded_inputs_and_preserves_unknowns(self):
        strong = dict.fromkeys(self.market, 75) | {"riskScore": 0}
        self.assertEqual(market_regime(strong), dict(
            regime="进攻", attack="66.00", defense="28.75", missing=[],
            multipliers=dict(trend=120, momentum=120, breakout=130, quality=90, reversal=100)))
        with localcontext() as context:
            context.prec = 3
            edge = market_regime(strong | {"breadthScore": Decimal("74.99999")})
            self.assertEqual((edge["attack"], edge["regime"]), ("66.00", "趋势"))
        for patch, regime in [
            ({}, "中性"),
            (dict(breadthScore=40, riskScore=60, volatilityScore=60), "防守"),
            (dict(volatilityScore=65, indexTrendScore=49), "均值回归"),
            (dict(breadthScore=70, volatilityScore=60, indexTrendScore=100,
                  marketVolumeScore=100, sentimentScore=100), "趋势"),  # defense exactly 48
        ]:
            result = market_regime(self.market | patch)
            self.assertEqual(result["regime"], regime)
            self.assertEqual(len(result["multipliers"]), 5)
        self.assertEqual(market_regime(self.market | {"riskScore": False, "breadthScore": 0}),
                         dict(regime=None, attack=None, defense=None,
                              missing=["市场风险分"], multipliers=None))
        result = market_regime(dict.fromkeys(self.market, 0) | {"riskScore": 100})
        self.assertEqual((result["attack"], result["defense"]), ("0.00", "70.00"))

    def test_closed_volume_window_does_not_include_today_in_average_or_round_up_a_hit(self):
        bars = [dict(volume=v) for v in (700, 100000, 100000, 100000, 100000, 100000, 149999)]
        ratio = observed_volume_ratio(bars)
        self.assertEqual(ratio, Fraction(149999, 100000))
        factors = {k: v for k, v in self.factors.items() if k not in ("volumeScore", "breakoutScore")}
        factors["relativeStrengthScore"] = 75
        _, rules = evaluate(self.key, 2, 3, factors, self.market, volume_ratio=ratio)
        self.assertFalse(rules[2]["hit"])
        self.assertIn("量比 1.49999", rules[2]["reasons"][1])
        self.assertIsNone(observed_volume_ratio(bars[-5:]))
        self.assertIsNone(observed_volume_ratio(bars[:-1] + [{}]))
        self.assertIsNone(observed_volume_ratio([{"volume": 0}] * 5 + bars[-1:]))
        for value in (True, -1, Decimal("NaN"), Decimal("1.5"), 2**53):
            with self.subTest(value=value), self.assertRaises(ValueError):
                observed_volume_ratio(bars[:-1] + [dict(volume=value)])


class ObservedResearchTests(unittest.TestCase):
    def test_reported_coverage_can_exceed_but_never_undercut_a_streak(self):
        from tests.test_pool_input import record, research_packet
        inputs = record(self.day)[0]
        stock, = inputs["evidence"]
        stock["entity_id"] = self.row["entity_id"]
        stock["bar"]["entity_id"] = stock["bar"]["payload"]["entity_id"] = self.row["entity_id"]

        def packets(streak, coverage, net):
            return [research_packet(stock, name, value, unit) for name, value, unit in (
                ("positive_flow_days", streak, "trading-days"), ("flow_coverage_days", coverage, "trading-days"),
                ("net_flow_5", net, "CNY"))]

        for facts in ((6, 5, 1), (5, 5, 0), (100, 99, 1)):
            with self.subTest(facts=facts), self.assertRaisesRegex(ValueError, "冲突"):
                self.check_rule("资金持续性", proofs=packets(*facts))
        self.assertTrue(self.check_rule("资金持续性", proofs=packets(6, 6, 5))["hit"])
        out = self.check_rule("资金持续性", proofs=packets(6, 6, 5), flows=[1]*6)
        self.assertTrue(out["hit"])
        self.assertNotIn("（6，", "".join(out["reasons"]))
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.check_rule("资金持续性", proofs=packets(6, 6, 5), flows=[1, 0, 1, 1, 1, 2])

    """Synthetic daily inputs. No promotion to the official five strategies."""

    def setUp(self):
        self.day = "2026-12-29"
        self.row = dict(entity_id="SH:stock:990001", source_time=self.day + "T15:00:00+08:00")
        self.cutoff = datetime.fromisoformat(self.day + "T16:00:00+08:00")
        self.bars = []
        day = date.fromisoformat(self.day)
        while len(self.bars) < 61:
            if day.weekday() < 5:
                self.bars.append(dict(trade_date=day.isoformat(), high=Fraction(101), low=Fraction(99),
                                      close=Fraction(100), volume=Fraction(1000)))
            day -= timedelta(days=1)
        self.bars.reverse()

    def check_rule(self, name, *, flows=None, index=None, proofs=None):
        def dated(values):
            return [(b["trade_date"], v) for b, v in zip(self.bars[-len(values):], values)] if values else None
        results = research(self.row, self.bars, proofs or [], self.day, self.cutoff,
                           main_inflows=dated(flows), shanghai_closes=dated(index))
        return next(r for r in results if r["group"] == "研究" and r["name"] == name)

    def test_net_flow_streak_stops_at_zero_and_never_skips_a_missing_day(self):
        for flows, hit in [
            ([-5, 0, 1, 2, 3], True), ([-6, 0, 1, 2, 3], False),
            ([9, 8, 0, 1, 2], False), ([9, 8, 1, 1, -1], False),
            ([9, None, 1, 2, 3], None), ([9, 1, 2, 3], None),
        ]:
            with self.subTest(flows=flows):
                self.assertIs(self.check_rule("资金持续性", flows=flows)["hit"], hit)
        with self.assertRaises(ValueError):
            self.check_rule("资金持续性", flows=[1, True, 1, 1, 1])
        stamp = self.row["source_time"]
        proof = dict(schema_version=0, source="synthetic", quality="available", received_time=stamp,
                     **self.row, payload=dict(entity_id=self.row["entity_id"], trade_date=self.day, batch_id="A",
                         field="positive_flow_days", unit="trading-days", value=4, observed_at=stamp,
                         known_at=stamp, recorded_at=stamp, upstream="synthetic", evidence_ref="sample"))
        with self.assertRaisesRegex(ValueError, "冲突"):
            self.check_rule("资金持续性", flows=[9, 8, 0, 1, 2], proofs=[proof])

    def test_relative_return_is_matched_to_benchmark_and_all_sessions(self):
        index = [3000] * 61
        self.bars[-1].update(high=106, close=105)
        self.assertFalse(self.check_rule("相对强弱RS", index=index)["hit"])  # exactly five points
        self.bars[-1]["close"] = 106
        result = self.check_rule("相对强弱RS", index=index)
        self.assertTrue(result["hit"])
        self.assertIn("相对上证综指", result["reasons"][0])
        self.assertFalse(self.check_rule("相对强弱RS", index=index[:-1] + [3060])["hit"])
        self.assertIsNone(self.check_rule("相对强弱RS", index=index[1:])["hit"])
        self.assertIsNone(self.check_rule("相对强弱RS", index=index[:8] + [None] + index[9:])["hit"])
        with self.assertRaisesRegex(ValueError, "交易日"):
            research(self.row, self.bars, [], self.day, self.cutoff,
                     shanghai_closes=[(self.day, 3000)] * 61)
        with self.assertRaisesRegex(ValueError, "点位"):
            self.check_rule("相对强弱RS", index=index[:-1] + [0])
        self.bars[-10]["volume"] = None
        self.assertIsNone(self.check_rule("相对强弱RS", index=index)["hit"])

    def test_old_indicator_precision_and_close_patterns(self):
        for bar, v in zip(self.bars[-6:], (70, 70, 70, 70, 72, 33)):
            bar["volume"] = v
        self.assertEqual(observed_volume_ratio(self.bars), Fraction(15, 32))
        self.assertEqual(_technical(self.bars)["volume_ratio"], Decimal("0.4687"))
        self.assertNotIn("band_width_ratio", _prior_setup(self.bars))
        self.bars[-2]["close"] = 99
        self.bars[-1].update(close=110, high=110)
        setup = _prior_setup(self.bars[-21:])
        self.assertTrue(setup["prior_weak_close"])
        self.assertGreater(setup["band_width_ratio"], Decimal("1.1"))
        self.assertEqual(_prior_setup(self.bars[-20:]), {})

    def test_latest_breakout_must_retest_before_today(self):
        self.bars[-4].update(close=102, high=103)
        self.bars[-3].update(close=101, low=100, high=102)
        self.bars[-2].update(close=102, high=103)
        self.bars[-1].update(close=104, high=104, volume=2000)
        self.assertTrue(self.check_rule("二次启动")["hit"])
        self.bars[-3]["close"] = 100
        self.assertFalse(self.check_rule("二次启动")["hit"])
        self.bars[-3]["close"] = 101
        self.bars[-2].update(close=104, high=104)
        self.assertFalse(_prior_setup(self.bars)["prior_breakout_retest_held"])
        self.assertNotIn("prior_breakout_retest_held", _prior_setup(self.bars[-35:]))
