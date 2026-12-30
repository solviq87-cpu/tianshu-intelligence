"""Synthetic raw prices and flows for the four-way fourteen-rule union."""

from copy import deepcopy
from decimal import Decimal
from unittest import TestCase

from tianshu.fourteen_scope import scope
from tests.test_daily_order import DAY, CUT, market
from tests.test_system_picks import at, listed


def keys(*numbers):
    return [f"SZ:stock:{i:06d}" for i in numbers]


def sample():
    rows, inputs, sectors, histories = [], [], [], {}
    for (row, bars, facts), pct in zip(market(), (12, 12, 10, 6, 20, -6, 20, 9)):
        rows.append(row)
        key = row["entity_id"]
        histories[key] = bars
        inputs.append(dict(entity_id=key, float_cap_cny=facts["float_cap_cny"], main_pct=pct,
                           main_inflow_cny=Decimal(row["amount"])*pct/100))
        sectors.append(dict(name=row["sector"], main_inflow_cny=len(rows)))
    sectors += [dict(name=f"额外{i}", main_inflow_cny=100+i) for i in range(22)]
    sectors[0]["main_inflow_cny"] = 90
    sectors[1]["main_inflow_cny"] = 91
    gate = dict(threshold_pct=6, known_at=at("15:30"), evidence_ref="sample", sectors=listed(sectors))
    run = dict(rows=rows, trade_date=DAY, batch_id="example", mode="synthetic", as_of=CUT,
               breadth=dict(qualified_observed=len(rows), universe_size=len(rows)))
    packet = dict(schema_version=0, entity_id="CN:market:A", quality="available", source="synthetic",
                  source_time=at("15:20"), received_time=at("15:30"),
                  payload=dict(entity_id="CN:market:A", trade_date=DAY, batch_id="example", mode="synthetic",
                               upstream="sample", evidence_ref="sample", known_at=at("15:40"),
                               universe_count=len(rows), observed_count=len(rows), current_seals=listed(keys(7)),
                               raw_scan=dict(universe=listed(inputs), model_state="cold", flow_gate=gate)))
    return run, packet, histories


class FourteenScope(TestCase):
    def test_seals_then_catchup_then_weighted_flow_then_trend(self):
        args = sample()
        before = deepcopy(args)
        # Equal scores retain light before heavy. Sector 3 is outside the top 25.
        self.assertEqual(scope(*args, [], []), keys(7, 2, 1, 8, 3))
        self.assertEqual(scope(*args, keys(5, 6, 7), keys(4, 3)), keys(7, 6, 2, 1, 8, 3, 4))
        self.assertEqual(args, before)
        rows = args[0]["rows"]
        # Seal presence independently establishes heat.
        rows[2]["sector"] = rows[6]["sector"]
        self.assertEqual(scope(*args, [], []), keys(7, 2, 1, 3, 8))
        # Raise the prior price plateau. The raw 20/60-day context now
        # reduces stock 2's weight to .42 without changing its money flow.
        bars = args[2][keys(2)[0]]
        for bar in bars[:-6]:
            bar.update(open="11", high="11", low="10", prior="11", close="11", amount="11000000")
        bars[-7].update(close="10", amount="10000000")
        self.assertEqual(scope(*args, [], []), keys(7, 1, 3, 8, 2))
        # Below 40亿 is excluded even when a prior group contains the name.
        raw = args[1]["payload"]["raw_scan"]
        raw["universe"]["items"][0]["float_cap_cny"] = 3_999_999_999
        self.assertEqual(scope(*args, keys(1), []), keys(7, 3, 8, 2))

    def test_top_twenty_and_nontransferable_slots_and_union_cap(self):
        run, packet, histories = sample()
        data = packet["payload"]
        inputs = data["raw_scan"]["universe"]["items"]
        # Twenty identical primary flows. The last light stock is outside the top twenty.
        for i, key in enumerate(keys(*range(9, 130))):
            row = dict(run["rows"][1], entity_id=key)
            run["rows"].append(row)
            histories[key] = [dict(bar, entity_id=key) for bar in histories[keys(2)[0]]]
            pct = 13 if i < 20 else 12
            inputs.append(dict(entity_id=key, float_cap_cny=50_000_000_000 if i < 15 else 4_000_000_000,
                               main_pct=pct, main_inflow_cny=Decimal(row["amount"])*pct/100))
        data["observed_count"] = data["universe_count"] = len(inputs)
        data["raw_scan"]["universe"]["count"] = len(inputs)
        run["breadth"] = dict(universe_size=len(inputs), qualified_observed=len(inputs))
        self.assertEqual(scope(run, packet, histories, [], []), keys(7, 24, 25, 26, 27, 28, 9, 10, 11, 12))
        self.assertEqual(scope(run, packet, histories, keys(*range(9, 130)), []), keys(7, *range(9, 128)))

    def test_unknown_incomplete_and_inconsistent_inputs(self):
        args = sample()
        raw = args[1]["payload"]["raw_scan"]
        gate = raw.pop("flow_gate")
        self.assertIsNone(scope(*args, [], []))
        raw["flow_gate"] = gate
        gate["known_at"] = at("15:41")
        with self.assertRaises(ValueError):
            scope(*args, [], [])
        gate["known_at"] = at("15:30")
        with self.assertRaises(ValueError):
            scope(*args, keys(1, 1), [])
        first = raw["universe"]["items"][0]
        first["main_pct"] = 99
        with self.assertRaises(ValueError):
            scope(*args, [], [])
        first["main_pct"] = None
        self.assertIsNone(scope(*args, [], []))
        first["main_pct"] = 12
        # Tied across the 25th boundary without a seal cannot prove heat.
        gate["sectors"]["items"][2]["main_inflow_cny"] = 8
        self.assertIsNone(scope(*args, [], []))
        gate["sectors"]["items"][2]["main_inflow_cny"] = 3
        args[2][keys(1)[0]] = args[2][keys(1)[0]][-24:]
        self.assertIsNone(scope(*args, [], []))
