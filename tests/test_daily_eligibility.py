import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal, localcontext

from contracts.daily_eligibility import (
    Contribution, DailyFacts, Ensemble, RiskReview, SnapshotKey, assess_daily,
)


class DailyEligibilityTests(unittest.TestCase):
    def setUp(self):
        self.key = SnapshotKey("SH:stock:000000", date(2020, 1, 2), "batch-1", "v2")
        self.facts = DailyFacts(
            self.key, quality="available", trade_status="traded", is_st=False,
            tradable=True, turnover_pct=3, amount=5_000_000, amount_unit="CNY",
            risk_score=20,
        )
        self.clear = RiskReview(self.key, "clear", "clear", "clear")
        self.strong = Ensemble(self.key, "1.0.0", (
            Contribution("trend", True, 100),
            Contribution("momentum", True, 100),
            Contribution("breakout", True, 100),
            Contribution("quality", False, 46),
            Contribution("reversal", False, 0),
        ))

    def test_full_weighted_result_overrides_single_hit(self):
        _, momentum, _, quality, reversal = self.strong.components
        weak = replace(self.strong, components=(
            Contribution("trend", False, 0), momentum,
            Contribution("breakout", False, Decimal("27.27")), quality, reversal,
        ))
        # Risk 20 gives 31.01 and 71.83 respectively. Momentum alone suggests 95.60.
        for ensemble, status in [(weak, "no_match"), (self.strong, "eligible")]:
            with self.subTest(status=status):
                decision = assess_daily(self.facts, self.clear, ensemble)
                self.assertEqual((decision.key, decision.status), (self.key, status))

    def test_incomplete_duplicate_or_wrong_version_is_not_a_result(self):
        parts = self.strong.components
        for bad in [
            None, replace(self.strong, components=(parts[1],)),
            replace(self.strong, components=parts[:-1] + (parts[1],)),
            replace(self.strong, version="1.0.1"),
            replace(self.strong, components=(replace(parts[0], hit=1),) + parts[1:]),
            replace(self.strong, components=(replace(parts[0], adjusted=Decimal("NaN")),) + parts[1:]),
        ]:
            with self.subTest(ensemble=bad):
                self.assertEqual(assess_daily(self.facts, self.clear, bad).status, "observe")

    def test_both_inputs_must_match_the_quote_snapshot(self):
        for patch in [
            {"entity_id": "SZ:stock:000000"}, {"trade_date": date(2020, 1, 3)},
            {"batch_id": "batch-2"}, {"snapshot_id": "v1"},
        ]:
            key = replace(self.key, **patch)
            for review, ensemble in [
                (replace(self.clear, key=key), self.strong),
                (self.clear, replace(self.strong, key=key)),
            ]:
                with self.subTest(patch=patch, review=review.key):
                    self.assertEqual(assess_daily(self.facts, review, ensemble).status, "observe")

    def test_quote_constraints_with_high_score(self):
        for patch, status in [
            ({"turnover_pct": None}, "observe"), ({"turnover_pct": 0}, "eligible"),
            ({"amount": 4_999_999}, "blocked"), ({"amount": 5_000_000}, "eligible"),
            ({"amount": 0}, "blocked"), ({"amount_unit": "kCNY"}, "observe"),
            ({"amount_unit": None}, "observe"), ({"amount_unit": "USD"}, "observe"),
            ({"risk_score": Decimal("84.99")}, "eligible"), ({"risk_score": 85}, "blocked"),
            ({"quality": "stale"}, "observe"), ({"is_st": True}, "blocked"),
            ({"trade_status": "suspended"}, "blocked"), ({"tradable": False}, "blocked"),
        ]:
            with self.subTest(patch=patch):
                facts = replace(self.facts, **patch)
                self.assertEqual(assess_daily(facts, self.clear, self.strong).status, status)

    def test_absence_and_invalid_numbers_do_not_become_defaults(self):
        for field in ("turnover_pct", "risk_score", "amount"):
            for bad in (None, True, -1, Decimal("NaN"), Decimal("Infinity"), "0"):
                with self.subTest(field=field, value=bad):
                    facts = replace(self.facts, **{field: bad})
                    self.assertEqual(assess_daily(facts, self.clear, self.strong).status, "observe")
        for patch in [{"quality": "conflict"}, {"is_st": None}, {"tradable": None},
                      {"trade_status": "unknown"}, {"risk_score": 101}]:
            with self.subTest(patch=patch):
                facts = replace(self.facts, **patch)
                self.assertEqual(assess_daily(facts, self.clear, self.strong).status, "observe")

    def test_market_specific_warning_names_do_not_match_unrelated_text(self):
        for market, name, expected in (
            ("SZ", "合成退", "blocked"), ("SH", "合成退", "eligible"),
            ("SH", "退市合成", "blocked"), ("SH", "XD*ST合成", "blocked"),
            ("SH", "XR合成", "eligible"), ("SZ", "合成ST", "eligible"),
            ("SZ", "合成退换", "eligible"), ("SH", "DR测试", "eligible"),
        ):
            with self.subTest(market=market, name=name):
                key = replace(self.key, entity_id=f"{market}:stock:990001")
                facts = replace(self.facts, key=key, name=name)
                result = assess_daily(facts, replace(self.clear, key=key), replace(self.strong, key=key))
                self.assertEqual(result.status, expected)

    def test_hard_risk_survives_high_score_and_missing_evidence(self):
        for field in ("market", "sector", "announcement"):
            with self.subTest(field=field):
                review = replace(self.clear, **{field: "block"})
                self.assertEqual(assess_daily(self.facts, review, self.strong).status, "blocked")
                self.assertEqual(assess_daily(self.facts, review, None).status, "blocked")
        facts = replace(self.facts, risk_score=85, turnover_pct=None)
        result = assess_daily(facts, None, self.strong)
        self.assertEqual(result.status, "blocked")
        self.assertTrue(any("85" in reason for reason in result.reasons))
        self.assertTrue(any("换手率" in reason for reason in result.reasons))

    def test_no_hits_requires_complete_evidence(self):
        parts = tuple(replace(p, hit=False) for p in self.strong.components)
        none_hit = replace(self.strong, components=parts)
        self.assertEqual(assess_daily(self.facts, self.clear, none_hit).status, "no_match")
        for field in ("market", "sector", "announcement"):
            with self.subTest(field=field):
                review = replace(self.clear, **{field: "unknown"})
                self.assertEqual(assess_daily(self.facts, review, none_hit).status, "observe")
                self.assertEqual(assess_daily(self.facts, review, self.strong).status, "observe")

    def uniform_score_status(self, raw, risk):
        parts = tuple(replace(p, adjusted=Decimal(raw)) for p in self.strong.components)
        ensemble = replace(self.strong, components=parts)
        facts = replace(self.facts, risk_score=Decimal(risk))
        return assess_daily(facts, self.clear, ensemble).status

    def test_threshold_precedes_display_rounding(self):
        for raw, risk, status in [
            ("49.3999", "20", "no_match"),
            ("49.39999999999999999999999999999999999999999999", "20", "no_match"),
            ("49.4", "20", "eligible"),
            ("49.4", "20.0000000000000000000000000000000000000000001", "no_match"),
        ]:
            with self.subTest(raw=raw, risk=risk), localcontext() as context:
                context.prec = 4
                self.assertEqual(self.uniform_score_status(raw, risk), status)

    def test_extreme_exponent_does_not_round_a_positive_penalty_to_zero(self):
        for raw, risk in [("45", "1e-100000000"), ("1e-100000000", "20")]:
            with self.subTest(raw=raw, risk=risk):
                self.assertIn(self.uniform_score_status(raw, risk), ("no_match", "observe"))
