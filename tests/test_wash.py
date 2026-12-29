"""Constructed point-in-time observations. No data source or legacy state."""

from datetime import date, timedelta
from decimal import Decimal
import unittest

from tianshu.pipeline import _scheduled_closure
from tianshu.wash import wash_evidence


def wash_fixture(rising=False, count=80):
    entity = "SZ:stock:009999"
    history = []
    day = date(2026, 1, 5)
    while len(history) < count:
        if not _scheduled_closure(day):
            i = len(history)
            close = 100+i if rising else 100
            if rising and i == count-1:
                close -= 2
            prior = int(history[-1]["close"]) if history else 100
            volume = 2_000_000
            if rising and i >= count-6:
                volume = (1_800_000, 1_700_000, 1_600_000, 1_200_000, 1_000_000, 800_000)[i-count]
            history.append(dict(entity_id=entity, trade_date=day.isoformat(), as_of=day.isoformat()+"T15:05:00+08:00",
                close=str(close), prior=str(prior), open=str(close), high=str(close+1 if rising else 108),
                low=str(close-4 if rising else 99), volume=str(volume), amount=str(close*volume),
                turnover="5", upper_limit=str(close+8)))
        day += timedelta(days=1)
    last = history[-1]
    row = dict(entity_id=entity, name="虚构案例", sector="虚构板块", status="eligible", price=last["close"],
               prior=last["prior"], amount=last["amount"], turnover="5")
    stamps = {k: last[k] for k in ("trade_date", "as_of")}
    proof = dict(entity_id=entity, batch_id="unit-batch", trade_date=last["trade_date"], known_at=last["as_of"],
        sector=row["sector"], upstream="unit-source", evidence_ref="private-flow", market_mean_pct=0, sector_hot=True,
        negative_news=False, main_pct=2, main_net_cny=6_000_000, super_net_cny=1_000_000, big_net_cny=5_000_000,
        flow_history=[dict(trade_date=b["trade_date"], main_net_cny=6_000_000) for b in history[-10:]])
    return row, history, dict(wash=proof, float_cap_cny=6_000_000_000), stamps


class WashTests(unittest.TestCase):
    def test_contraction_and_non_equivalence_to_pool_entry(self):
        row, history, features, when = wash_fixture(True, 120)
        features["wash"]["flow_history"] = []
        result = wash_evidence(row, history, features, **when)
        self.assertEqual(result["shape"], "洗盘")
        self.assertGreaterEqual(result["wash_score"], 2)
        self.assertGreaterEqual(result["relay_score"], 5)
        self.assertEqual(result["score"], max(result["relay_score"], result["wash_score"]))
        self.assertIsNone(result["repair"])
        self.assertFalse(result["formal"])
        self.assertNotIn("private-flow", str(result))
        features["wash"]["sector_hot"] = False
        self.assertFalse(wash_evidence(row, history, features, **when)["hit"])
        features["wash"]["market_mean_pct"] = -2
        self.assertTrue(wash_evidence(row, history, features, **when)["hit"])

    def test_low_range_flow_gates_and_missing_history(self):
        row, history, features, when = wash_fixture()
        result = wash_evidence(row, history, features, **when)
        self.assertEqual((result["shape"], result["accumulation_score"]), ("吸筹", 4))
        for r in history:
            r["high"] = "101"
        self.assertFalse(wash_evidence(row, history, features, **when)["hit"])
        proof = features["wash"]
        proof["flow_history"] = []
        self.assertIsNone(wash_evidence(row, history, features, **when)["hit"])
        proof.update(main_net_cny=2_000_000, main_pct=Decimal(".8"))
        self.assertIs(wash_evidence(row, history, features, **when)["hit"], False)

    def test_repair_veto_and_future_or_mixed_evidence(self):
        row, history, features, when = wash_fixture(True)
        window = wash_evidence(row, history[-30:], features, **when)
        self.assertIsNotNone(window["wash_score"])
        self.assertIsNone(window["relay_score"])
        self.assertIsNone(window["hit"])
        self.assertIsNone(wash_evidence(row, history[-39:], features, **when)["hit"])
        for r in history[-2:]:
            r["high"] = r["upper_limit"] = r["close"]
        blocked = wash_evidence(row, history, features, **when)
        self.assertIs(blocked["repair"], False)
        self.assertFalse(blocked["hit"])
        for key, wrong in (("known_at", when["trade_date"]+"T15:05:01+08:00"),
                           ("entity_id", "SZ:stock:009998"), ("sector", "另一板块"), ("trade_date", "2020-01-02")):
            mismatch = features | dict(wash=features["wash"] | {key: wrong})
            with self.subTest(key=key), self.assertRaises(ValueError):
                wash_evidence(row, history, mismatch, **when)
        features["wash"]["flow_history"].reverse()
        with self.assertRaises(ValueError):
            wash_evidence(row, history, features, **when)


if __name__ == "__main__":
    unittest.main()
