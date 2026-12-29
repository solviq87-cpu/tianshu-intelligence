"""Fictitious observations only. No production data, persisted models or claims."""

from copy import deepcopy
from decimal import Decimal
from math import exp, prod
from unittest import TestCase

from tianshu.frontier import prepare_frontier
from tianshu.frontier_training import _accumulate, _fit, train_frontier
from tianshu.pool_archive import _previous
from tests.test_frontier import SCAN, SHAPE, SHAPE_BINS, fixture


TRAINING = dict(training_ref="isolated-training-receipt", trained_at="2026-12-28T16:00:00+08:00")


def history():
    # One fitting code, one code held out for calibration. Only the former
    # closes within 0.3 points of limit. Both touch it earlier in the series.
    runs = []
    day = "2026-12-28"
    for i in reversed(range(41)):
        stamp = day + "T15:10:00+08:00"
        rows = []
        for code in ("000001", "000005"):
            price = ("11" if code == "000001" else "10.96") if i == 40 else "10"
            high = "11" if i in (37, 40) else "10.1"
            rows.append(dict(entity_id="SZ:stock:"+code, name="合成训练", price=price, prior="10",
                             amount="10000", received_time=stamp, source_time=day+"T15:00:00+08:00",
                             bar=dict(open="10", high=high, low="9.9", close=price, limit_pct="10", volume="1000")))
        runs.append(dict(trade_date=day, mode="synthetic", batch_id="sample-"+day, as_of=stamp, rows=rows,
                         breadth=dict(universe_size=2, qualified_observed=2)))
        day = _previous(day)
    return runs[::-1]


class TrainingTests(TestCase):
    def test_next_day_targets_calibration_split_and_reconciliation(self):
        runs = history()
        original = deepcopy(runs)
        models = train_frontier(runs, **TRAINING)
        self.assertEqual(runs, original)
        self.assertEqual(models[SCAN]["totals"], [78, 4, 2])
        self.assertEqual(models[SHAPE]["totals"], [20, 1])
        self.assertEqual(models[SHAPE]["features_through"], runs[-2]["as_of"])
        self.assertEqual(models[SHAPE]["labels_through"], runs[-1]["as_of"])
        cal = models[SHAPE]["calibration"]
        # All singleton counts are below 30. Only the fitting code contributes
        # to the intercept; all records still count in the final frequency table.
        self.assertEqual(cal["intercept"], Decimal("-2.1972"))
        expected = .4 * prod(1-.00005/(1+.12*i) for i in range(60))
        self.assertEqual(cal["scale"], Decimal(f"{expected:.4f}"))
        self.assertEqual(cal["pairs"], [])
        run, packet, _ = fixture()
        packet["payload"]["models"] = models
        self.assertEqual(set(prepare_frontier(packet, run)["models"]), {SCAN, SHAPE})

    def test_pair_update_against_symmetric_scalar_fit(self):
        # Only the joint bins carry information, the independent effects vanish.
        samples, table = [], {}
        for first, second in ((0, 0), (1, 0), (0, 1), (1, 1)):
            bins = tuple(enumerate((first, second, *SHAPE_BINS[2:])))
            for j in range(500):
                hit = int(j < (450 if first == second else 50))
                samples.append((bins, hit))
                _accumulate(table, bins, (hit,))
        cal = _fit(samples, table)
        scalar = 0
        for i in range(60):
            scalar += .5 / (1+.12*i) * ((.9 - 1/(1+exp(-scalar)))/4 - .0001*scalar)
        self.assertEqual(len(cal["pairs"]), 4)
        for term in cal["pairs"]:
            a, b = term["bins"]
            expected = scalar if a[1] == b[1] else -scalar
            self.assertEqual(term["coefficient"], Decimal(f"{expected:.3f}"))

    def test_warmup_is_not_a_forward_label_or_unmeasured_replacement(self):
        runs = history()[-6:]
        model = train_frontier(runs, targets=(SCAN,), **TRAINING)[SCAN]
        self.assertEqual(model["totals"], [8, 4, 2])
        self.assertEqual(next(c["counts"] for c in model["cells"] if c["bins"] == [[12, 1]]), [8, 4, 2])
        with self.assertRaises(ValueError):
            train_frontier(runs, targets=(SHAPE,), **TRAINING)
        runs[3]["rows"][0]["amount"] = None
        with self.assertRaises(ValueError):
            train_frontier(runs, targets=(SCAN,), **TRAINING)

    def test_name_change_cannot_bridge_training_features_and_next_day_labels(self):
        runs = history()
        runs[-2]["rows"][0]["name"] = "同码另一名称"
        for target in (SCAN, SHAPE):
            with self.subTest(target=target), self.assertRaisesRegex(ValueError, "身份延续待核"):
                train_frontier(runs, targets=(target,), **TRAINING)

    def test_reject_gap_late_label_or_receipt_mixed_or_incomplete_universe(self):
        runs = history()
        for variant in (runs[:-4]+runs[-3:], runs+[runs[-1]], [runs[0] | {"mode": "historical"}, *runs[1:]],
                        [runs[0] | {"breadth": {"universe_size": 3, "qualified_observed": 2}}, *runs[1:]]):
            with self.assertRaises(ValueError):
                train_frontier(variant, **TRAINING)
        with self.assertRaises(ValueError):
            train_frontier(runs, **(TRAINING | {"trained_at": runs[-2]["as_of"]}))
        runs[2]["rows"][0]["received_time"] = runs[-1]["as_of"]
        with self.assertRaises(ValueError):
            train_frontier(runs, **TRAINING)
