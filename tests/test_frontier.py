"""Isolated synthetic sufficient statistics. No real model or data access."""

from collections import defaultdict
from copy import deepcopy
from decimal import Decimal
from itertools import combinations
import json
import math
from unittest import TestCase

from contracts.observation import parse_timestamp
from tianshu.daily_patterns import _bars
from tianshu.frontier import _bins, frontier_pools, frontier_row, prepare_frontier
from tianshu.pool_archive import _previous
from tianshu.pool_filters import scan_prefilter
from tianshu.pools import project_pools
from tests.test_pools import DAY, CUT, SOURCE, analyzed, batch


SCAN, SHAPE = "全市场扫描", "形态前沿"
# Hand-derived bins for price=10, daily high/low=11/9, constant volume.
SCAN_BINS = (3, 1, 2, 2, 3, 0, 1, 2, 0, 2, 0, 0, 1, 1, 0, 1, 0)
SHAPE_BINS = (0, 2, 2, 1, 0, 0, 0, 1, 3, 0, 0)


def training(name):
    # The two distinguished features are individually uninformative. Jointly,
    # their selected bins have twice the base event rate.
    shape = name == SHAPE
    reference = SHAPE_BINS if shape else SCAN_BINS
    histogram = defaultdict(lambda: [0, 0] if shape else [0, 0, 0])
    for a, b, hits in ((0, 0, 20), (1, 0, 0), (0, 1, 0), (1, 1, 20)):
        choices = list(reference)
        choices[0] += a
        choices[1] += b
        for length in (1, 2):
            for key in combinations(enumerate(choices), length):
                histogram[key][0] += 100
                histogram[key][1] += hits
                if not shape:
                    histogram[key][2] += 30
    fields = [dict(bins=list(map(list, key)), counts=counts) for key, counts in histogram.items()]
    calibration = dict(intercept=-2, scale=1, pairs=[
        dict(bins=[[0, 0], [1, 2]], coefficient=Decimal(".75"))])
    return dict(version=1 if shape else 3, features_through="2026-12-25T15:00:00+08:00",
                labels_through="2026-12-28T15:05:00+08:00", trained_at="2026-12-28T17:00:00+08:00",
                training_ref="synthetic-model-evidence", totals=[400, 40] if shape else [400, 40, 120],
                cells=fields, calibration=calibration if shape else None)


def fixture(size=1):
    day, bars = DAY, []
    for _ in range(60):
        bars.append(dict(open="10", high="11", low="9", close="10", volume=1000,
                         amount="10000", prior="10", limit_pct="10", trade_date=day, turnover="4"))
        day = _previous(day)
    bars.reverse()
    run = batch(None)
    stock = analyzed(bars)
    run["rows"] = [stock | dict(entity_id=f"SH:stock:99{i:04d}", signal_id=f"s{i}", snapshot_id=f"p{i}")
                   for i in range(size)]
    run["breadth"] = dict(universe_size=size, qualified_observed=size)
    packet = dict(schema_version=0, source="synthetic-origin", quality="available",
                  source_time=SOURCE, received_time=SOURCE, entity_id="CN:market:A",
                  payload=dict(entity_id="CN:market:A", upstream="synthetic-input", evidence_ref="private-test",
                               known_at=SOURCE, batch_id=run["batch_id"], trade_date=DAY,
                               universe=[r["entity_id"] for r in reversed(run["rows"])],
                               models={name: training(name) for name in (SCAN, SHAPE)}))
    return run, packet, bars


def project(run, packet, bars):
    context = prepare_frontier(packet, run)
    details = []
    for row in run["rows"]:
        scan = scan_prefilter(row, bars, {"float_cap_cny": 5_000_000_000}, trade_date=DAY, as_of=CUT)
        item = dict(signal_id=row["signal_id"], snapshot_id=row["snapshot_id"])
        if context:
            item["frontier"] = frontier_row(context, row, bars, scan)
        details.append(item)
    pools = frontier_pools(context, run, details, project_pools(run))
    return {p["name"]: p for p in pools}, details


class FrontierTests(TestCase):
    def test_two_targets_and_calibrated_shape_match_closed_form(self):
        run, packet, rows = fixture()
        original = deepcopy((run, packet, rows))
        bars = _bars(rows, run["rows"][0], DAY, parse_timestamp(CUT))
        self.assertEqual(_bins(SCAN, bars), tuple(enumerate(SCAN_BINS)))
        self.assertEqual(_bins(SHAPE, bars), tuple(enumerate(SHAPE_BINS)))
        result, details = project(run, packet, rows)
        self.assertEqual(original, (run, packet, rows))
        values = details[0]["frontier"]
        self.assertAlmostEqual(float(values[SCAN]["probability"]), 1/(1+9*2**(-.6/9)), places=13)
        self.assertEqual(values[SCAN]["up3_pct"], "30.0")
        self.assertAlmostEqual(float(values[SHAPE]["probability"]), 1/(1+math.exp(1.25)), places=13)
        self.assertEqual(result[SCAN]["members"][0]["signal_id"], result[SHAPE]["members"][0]["signal_id"])
        self.assertNotIn("private-test", json.dumps([result, details], allow_nan=False))

    def test_limits_stable_order_and_original_daily_blocks(self):
        data = fixture(31)
        data[0]["rows"][-1].update(status="blocked", reasons=["既有公告硬否决"])
        result, _ = project(*data)
        for name, top in ((SCAN, 30), (SHAPE, 20)):
            members = result[name]["members"]
            self.assertEqual([r["signal_id"] for r in members], [f"s{i}" for i in range(30, 30-top, -1)])
            self.assertFalse(members[0]["formal"])
            self.assertEqual(members[0]["status"], "blocked")
            self.assertIn("既有公告硬否决", members[0]["reasons"])

    def test_unavailable_model_is_not_an_empty_selection(self):
        run, packet, bars = fixture()
        self.assertEqual(project(run, None, bars)[0][SCAN]["state"], "not_run")
        uncalibrated = deepcopy(packet)
        uncalibrated["payload"]["models"][SHAPE]["calibration"] = None
        result, _ = project(run, uncalibrated, bars)
        self.assertEqual(result[SHAPE]["state"], "missing")
        self.assertEqual(result[SCAN]["state"], "ready")
        uncalibrated["payload"]["models"].pop(SHAPE)
        self.assertEqual(project(run, uncalibrated, bars)[0][SHAPE]["state"], "not_run")
        partial = run | {"breadth": {"universe_size": 2, "qualified_observed": 1}}
        self.assertEqual(project(partial, packet, bars)[0][SCAN]["state"], "missing")
        self.assertEqual(project(run, packet, bars[-39:])[0][SHAPE]["state"], "missing")
        run["rows"][0]["amount"] = bars[-1]["amount"] = None
        self.assertEqual(project(run, packet, bars)[0][SCAN]["state"], "missing")
        run["rows"][0]["price"] = bars[-1]["close"] = "10.95"
        for name in (SCAN, SHAPE):
            result, _ = project(run, packet, bars)
            self.assertEqual((result[name]["state"], result[name]["members"]), ("ready", []))

    def test_bad_margins_conflicting_proof_lookahead_and_duplicate_cells(self):
        run, packet, bars = fixture()
        old = packet["payload"]["models"][SCAN]
        for patch in (dict(totals=[400, 41, 120]), dict(totals=[400, True, 120]),
                      dict(version=2), dict(cells=old["cells"] + [old["cells"][0]]),
                      dict(cells=old["cells"][:-1]), dict(trained_at="2026-12-29T15:31:00+08:00"),
                      dict(labels_through=old["features_through"]), dict(training_ref="")):
            changed = deepcopy(packet)
            changed["payload"]["models"][SCAN].update(patch)
            with self.subTest(fields=list(patch)), self.assertRaises(ValueError):
                prepare_frontier(changed, run)
        with self.assertRaises(ValueError):
            prepare_frontier(packet, run | {"mode": "historical"})
        with self.assertRaises(ValueError):
            prepare_frontier(packet, run | {"batch_id": "other"})
        with self.assertRaises(ValueError):
            project(run, packet, bars[:40]+bars[41:])
