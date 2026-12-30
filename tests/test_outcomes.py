"""Synthetic archived decisions only. No real calendar, provider or execution."""
from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import json
import unittest

from tests.test_workbench import fixture
from tianshu.outcomes import evaluate_outcomes
from tianshu.pipeline import analyze


def outcome_fixture():
    """A Friday cohort, two subsequent completed sessions and one pending window."""
    runs, conditions = [], []
    for day, prior, price, low in (("2026-07-10", 99, 100, 98),
                                   ("2026-07-13", 100, 100, 96),
                                   ("2026-07-14", 100, 105, 99)):
        data, ref, _ = fixture("synthetic", day=day)
        row, = data["evidence"]
        entity = row["entity_id"]
        quote, = data["observations"]
        quote["source"] = ref["source"] = "synthetic"
        quote["payload"].update(reference_close_cny=prior, close_cny_unadjusted=price)
        ref["closes"][entity], ref["reference_closes"][entity] = price, prior
        row["amount"] = price * 50000
        row["bar"] = dict(schema_version=0, source="合成日线", quality="available", entity_id=entity,
                          source_time=quote["source_time"], received_time=quote["received_time"],
                          payload=dict(entity_id=entity, trade_date=day, batch_id=ref["batch_id"],
                                       evidence_ref="private-bar", upstream="合成日线", known_at=ref["as_of"],
                                       price_basis="unadjusted", currency="CNY", volume_unit="share",
                                       open=price, high=price + 1, low=low, close=price, volume=50000))
        if day == "2026-07-14":
            row["sector_risk"]["blocked"] = True
        runs.append(analyze(data, ref, datetime.fromisoformat(ref["as_of"])))
        if day != "2026-07-10":
            conditions.append(dict(entity_id=entity, trade_date=day, source="合成每日成交条件",
                                   evidence_ref="private-record-" + day, known_at=ref["as_of"],
                                   trade_status="traded", corporate_action=False, limit="none",
                                   buyable=True, sellable=True))
    calendar = dict(source="合成日历", evidence_ref="private-calendar", known_at=runs[0]["as_of"],
                    days={"2026-07-10": True, "2026-07-11": False, "2026-07-12": False,
                          "2026-07-13": True, "2026-07-14": True})
    spec = dict(mode="synthetic", start_date="2026-07-10", end_date="2026-07-10",
                horizons=[1, 2, 3], calendar=calendar, conditions=conditions,
                costs=dict(buy_bps=3, sell_bps=8, slippage_bps=5, stress_bps=10))
    return runs, spec, datetime.fromisoformat("2026-07-14T16:00:00+08:00")


class OutcomeTests(unittest.TestCase):
    def setUp(self):
        self.runs, self.spec, self.now = outcome_fixture()

    def result(self):
        return evaluate_outcomes(self.runs, self.spec, self.now)

    def test_original_observation_and_executable_label_are_separate(self):
        before = deepcopy(self.runs)
        result = self.result()
        one, two, three = result["rows"]
        self.assertEqual((one["exit_date"], one["state"], one["execution"]),
                         ("2026-07-13", "mature", "blocked"))
        self.assertIn("T+1", one["reason"])
        self.assertEqual((two["gross_pct"], two["mae_pct"], two["close_mae_pct"]),
                         ("5.00000000", "-4.00000000", "0.00000000"))
        self.assertEqual((two["status"], two["invalidated"], two["execution"]),
                         ("eligible", True, "simulated"))
        for key, slip in (("net_pct", 5), ("stress_pct", 15)):
            gross_in = Decimal(100 * (10000 + slip) * 10003)
            gross_out = Decimal(105 * (10000 - slip) * 9992)
            self.assertEqual(two[key], f"{(gross_out / gross_in - 1) * 100:.8f}")
        self.assertEqual((three["state"], three["exit_date"], three["net_pct"]), ("pending", None, None))
        self.assertEqual(result["counts"]["total"], 3)
        self.assertEqual(self.runs, before)
        self.assertNotIn("private-", json.dumps(result))
        self.assertEqual(result, evaluate_outcomes(self.runs[::-1] + self.runs, self.spec, self.now))

    def test_windows_and_conditions_do_not_assume_permissions_or_costs(self):
        for i, patch in ((0, {"limit": "up"}), (1, {"limit": "down"}),
                         (0, {"buyable": False}), (1, {"sellable": False})):
            spec = deepcopy(self.spec)
            spec["conditions"][i].update(patch)
            row = evaluate_outcomes(self.runs, spec, self.now)["rows"][1]
            self.assertEqual((row["execution"], row["net_pct"]), ("blocked", None))
        del self.spec["costs"]["sell_bps"]
        self.assertEqual(self.result()["rows"][1]["execution"], "unknown")
        self.spec["costs"]["sell_bps"] = 0
        self.assertEqual(self.result()["rows"][1]["execution"], "simulated")
        self.spec["conditions"] = []
        row = self.result()["rows"][1]
        self.assertEqual((row["state"], row["observed_pct"], row["net_pct"]), ("unknown", "5.00000000", None))
        del self.spec["calendar"]["days"]["2026-07-12"]
        self.assertTrue(all(r["state"] == "unknown" for r in self.result()["rows"]))

    def test_witnessed_split_rebases_returns_but_keeps_the_observed_prices(self):
        from tests.test_chart_evidence import adjusted_history
        changes = adjusted_history()[:3]
        changes[0]["rows"][0]["adjustment"]["action"] = "none"
        for i, run in enumerate(self.runs):
            row, = run["rows"]
            f = 1 if i < 2 else 2
            equity = changes[i]["rows"][0]["adjustment"] | dict(
                factor=str(f), action="split" if i == 2 else "none", base_date=self.runs[0]["trade_date"],
                previous_trade_date=self.runs[i-1]["trade_date"] if i else "2026-07-09",
                trade_date=run["trade_date"], source_time=row["source_time"],
                received_time=row["received_time"], known_at=run["as_of"])
            row["adjustment"] = equity
        self.spec["conditions"][1]["corporate_action"] = True
        last = self.runs[-1]["rows"][0]
        last.update(price="52.5", prior="50")
        last["bar"].update(close="52.5", low="49.5")
        two = self.result()["rows"][1]
        self.assertTrue(two["adjusted"])
        self.assertEqual((two["exit_price"], two["gross_pct"], two["net_pct"]),
                         ("52.5", "5.00000000", "4.77970252"))
        last["adjustment"]["factor"] = "3"
        self.assertIsNone(self.result()["rows"][1]["net_pct"])

    def test_suspension_delisting_and_adjustment_remain_in_denominator(self):
        self.spec["horizons"] = [2]
        self.spec["conditions"][0]["corporate_action"] = True
        self.assertIn("除权", self.result()["rows"][0]["reason"])
        self.spec["conditions"][0]["corporate_action"] = False
        self.runs[-1]["rows"][0]["prior"] = "99"
        self.assertIsNone(self.result()["rows"][0]["gross_pct"])
        self.runs.pop()
        for state in ("suspended", "delisted"):
            self.spec["conditions"][1].update(trade_status=state, limit=None, sellable=False, buyable=False)
            result = self.result()
            row, = result["rows"]
            self.assertEqual((row["state"], row["execution"], row["net_pct"]), ("unknown", "blocked", None))
            self.assertEqual(result["counts"]["delisted"], int(state == "delisted"))
            self.assertEqual(result["counts"]["total"], 1)

    def test_late_evidence_and_original_block_are_never_backdated(self):
        self.runs[-1]["verified_at"] = "2026-07-14T15:45:00+08:00"
        self.runs[0]["rows"][0]["status"] = "blocked"
        row = self.result()["rows"][1]
        self.assertEqual((row["known_at"], row["execution"], row["net_pct"]),
                         (self.runs[-1]["verified_at"], "not_selected", None))
        self.spec["conditions"][0]["known_at"] = "2026-07-15T15:10:00+08:00"
        with self.assertRaises(ValueError):
            self.result()

    def test_session_stop_uses_last_required_clock_and_never_changes_a_prior_entry(self):
        row = self.runs[1]["rows"][0]
        day = self.runs[1]["trade_date"]
        stamp = day + "T14:59:58+08:00"
        stop = row["risk_stop"] = dict(entity_id=row["entity_id"], trade_date=day, source_time=stamp,
                                       known_at=stamp, checked_at=day+"T15:00:00+08:00")
        exact = self.result()["rows"][1]
        self.assertEqual((exact["entry_interrupted"], exact["execution"]), (True, "blocked"))
        stop["checked_at"] = day + "T15:00:00.001+08:00"
        once, held = self.result()["rows"][:2]
        self.assertFalse(once["invalidated"])
        self.assertEqual((held["invalidated"], held["entry_interrupted"], held["execution"]),
                         (True, False, "simulated"))
        self.assertIn("盘中硬风险", held["invalidation_reason"])
        stop["entity_id"] = "SZ:stock:990098"
        with self.assertRaisesRegex(ValueError, "后验证券"):
            self.result()

    def test_expired_first_commit_is_not_an_available_daily_entry(self):
        for run in self.runs:
            run["mode"] = "daily"
        self.spec["mode"] = "daily"
        run = self.runs[0]
        run["expires_at"] = "2026-07-10T16:00:00+08:00"
        run["captured_at"] = "2026-07-10T15:59:59.999+08:00"
        self.assertEqual(self.result()["rows"][1]["execution"], "simulated")
        run["captured_at"] = run["expires_at"]
        two = self.result()["rows"][1]
        self.assertEqual((two["execution"], two["net_pct"], two["observed_pct"]),
                         ("blocked", None, "5.00000000"))
        self.assertTrue(two["late_capture"])
