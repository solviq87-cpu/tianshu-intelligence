"""Isolated artificial close publications and count tables. No source access."""

from copy import deepcopy
from decimal import Decimal
from unittest import TestCase

from tianshu.frontier import prepare_frontier
from tianshu.pools import _member
from tianshu.reserve import _profile, _volume, reserve_projection
from tests.test_frontier import DAY, CUT, SCAN, fixture


NAME = "蓄势池"


def listed(items):
    return dict(count=len(items), items=items)


def archive(size=2, sectors=1):
    run, model, bars = fixture(size*sectors)
    groups, sealed, histories = [], [], {}
    for i in range(sectors):
        name, members = f"合成板块{i}", []
        for j, row in enumerate(run["rows"][size*i:size*(i+1)]):
            key = row["entity_id"]
            row.update(sector=name, bar={"upper_limit": "11"})
            if j == 0:
                sealed.append(key)
                row.update(price="11", amount="11000")
            else:
                histories[key] = [b | dict(entity_id=key, snapshot_id=row["snapshot_id"], as_of=CUT)
                                  for b in bars]
            members.append(dict(entity_id=key, pct=10 if j == 0 else 0, streak=2 if j == 0 else 0,
                                main_inflow_cny=0, main_pct=0, float_cap_cny=3_500_000_000))
        groups.append(dict(name=name, pct=0, main_inflow_cny=0, members=listed(members)))
    receipt = deepcopy(model)
    data = receipt["payload"]
    del data["models"], data["universe"]
    data.update(universe_count=size*sectors, observed_count=size*sectors, current_seals=listed(sealed),
                sectors=listed(groups), mode=run["mode"], snapshot_at=DAY+"T15:00:00+08:00")
    return run, receipt, model, histories


def project(run, receipt, model, histories):
    ctx = prepare_frontier(model, run)
    output, meta = reserve_projection(run, receipt, frontier=ctx, histories=histories, member=_member)
    return *output[NAME], meta[NAME]


class ReserveTests(TestCase):
    def test_original_target_only_and_cap_gate_independent_of_scan_prefilter(self):
        data = archive()
        before = deepcopy(data)
        members, gaps, _ = project(*data)
        self.assertEqual(before, data)
        self.assertEqual((gaps, len(members)), (0, 1))
        self.assertFalse(members[0]["formal"])
        self.assertIn("原规则分 47", members[0]["reasons"][0])
        self.assertIn("10.4%", members[0]["reasons"][1])
        # The original sector receipt and this stock's daily bar cover the
        # same effective close even when published later or in another zone.
        aligned = deepcopy(data)
        receipt = aligned[1]["payload"]
        stock = receipt["sectors"]["items"][0]["members"]["items"][1]
        bar = aligned[0]["rows"][1]["bar"]
        bar.update(source="unit-close", source_time=DAY+"T07:00:00Z", received_time=receipt["known_at"],
                   float_cap_cny=stock["float_cap_cny"], total_cap_cny=9_000_000_000)
        stock["float_cap_cny"] = None
        original = deepcopy(aligned)
        member, = project(*aligned)[0]
        self.assertEqual(original, aligned)
        self.assertIn("同股同刻日线原件", member["reasons"][0])
        self.assertIn("原规则分 47", member["reasons"][0])
        self.assertFalse(member["formal"])
        for change in (dict(source_time=None), dict(source_time=DAY+"T15:00:01+08:00"),
                       dict(received_time=DAY+"T15:30:01+08:00"), dict(received_time=None),
                       dict(float_cap_cny=None)):
            missing = deepcopy(aligned)
            missing[0]["rows"][1]["bar"].update(change)
            self.assertEqual(project(*missing)[:2], ([], 2))
        bar["float_cap_cny"] = 3_490_000_000
        self.assertEqual(project(*aligned)[:2], ([], 0))
        stock["float_cap_cny"] = 3_500_000_000
        with self.assertRaisesRegex(ValueError, "流通市值冲突"):
            project(*aligned)
        # 30% on the other target must never qualify a tiny security.
        small = data[1]["payload"]["sectors"]["items"][0]["members"]["items"][1]
        small["float_cap_cny"] = 3_490_000_000
        self.assertEqual(project(*data)[:2], ([], 0))
        model = data[2]["payload"]["models"][SCAN]
        for values in (model["totals"], *(x["counts"] for x in model["cells"])):
            values[1] = values[0] // 4
        self.assertIn("25.0%", project(*data)[0][0]["reasons"][1])

    def test_publication_order_limits_and_original_risk_are_preserved(self):
        data = archive(8, 7)
        p = data[1]["payload"]
        p["current_seals"]["items"].reverse()
        data[0]["rows"][49].update(status="blocked", reasons=["既有风险"])
        members, gaps, meta = project(*data)
        self.assertEqual(gaps, 0)
        self.assertEqual([r["signal_id"] for r in members],
                         [f"s{i}" for i in [50, 51, 52, 53, 54, 41, 42, 43, 44, 45, 46]])
        self.assertIn("既有风险", meta["inactive"][0]["reasons"])
        # The seventh member in this sector can outrank earlier members on
        # actual receipt amounts. The risk vacancy must remain unfilled.
        item = p["sectors"]["items"][-1]["members"]["items"][-1]
        item.update(main_inflow_cny=1_000, main_pct=10)
        self.assertEqual(project(*data)[0][0]["signal_id"], "s55")

    def test_fallback_rebuilds_fund_order_before_truncating(self):
        run, receipt, model, histories = archive(2, 9)
        p = receipt["payload"]
        p["current_seals"] = listed([])
        for i, group in enumerate(p["sectors"]["items"]):
            group.update(pct=3, main_inflow_cny=i+1)
            run["rows"][i*2].update(price="10", amount="10000", name="ST合成")
            group["members"]["items"][0].update(pct=0, streak=0)
        members, gaps, _ = project(run, receipt, model, histories)
        self.assertEqual(gaps, 0)
        self.assertEqual([m["signal_id"] for m in members], [f"s{i}" for i in (17, 15, 13, 11, 9, 7)])
        p["sectors"]["items"].reverse()
        self.assertEqual(project(run, receipt, model, histories)[0], members)

    def test_hot_branch_and_fallback_use_separate_conditions(self):
        data = archive()
        group = data[1]["payload"]["sectors"]["items"][0]
        group["members"]["items"][0]["streak"] = 1
        self.assertEqual(project(*data)[:2], ([], 0))
        group["pct"] = 2
        self.assertEqual(len(project(*data)[0]), 1)
        data[0]["rows"][0].update(price="10", amount="10000", name="ST合成")
        group["members"]["items"][0].update(pct=0, streak=0)
        data[1]["payload"]["current_seals"] = listed([])
        group.update(pct=Decimal("2.5"), main_inflow_cny=0)
        self.assertEqual(project(*data)[:2], ([], 0))
        group["main_inflow_cny"] = 1
        self.assertIn("补入", project(*data)[0][0]["reasons"][-1])

    def test_incomplete_close_receipts_and_models_never_produce_true_zero(self):
        run, receipt, model, histories = archive()
        self.assertEqual(reserve_projection(run, None, frontier=None, histories={}, member=_member), ({}, {}))
        self.assertEqual(project(run, receipt, None, histories)[:2], ([], 2))
        for patch in (dict(snapshot_at=DAY+"T09:58:00+08:00"), dict(observed_count=1),
                      dict(current_seals=None), dict(sectors=dict(count=1, items=[]))):
            partial = receipt | dict(payload=receipt["payload"] | patch)
            self.assertEqual(project(run, partial, model, histories)[:2], ([], 2))
        for key in ("streak", "main_pct", "main_inflow_cny", "float_cap_cny"):
            partial = deepcopy(receipt)
            partial["payload"]["sectors"]["items"][0]["members"]["items"][1][key] = None
            self.assertEqual(project(run, partial, model, histories)[:2], ([], 2))
        self.assertEqual(project(run, receipt, model, {})[:2], ([], 2))
        record = next(iter(histories.values()))
        record[-6]["amount"] = None
        self.assertEqual(project(run, receipt, model, histories)[:2], ([], 2))

    def test_no_external_rank_or_mismatched_evidence(self):
        run, receipt, model, histories = archive()
        for patch in (dict(rank=1), dict(probability=80), dict(pct=1), dict(main_pct=10), dict(streak=2)):
            invalid = deepcopy(receipt)
            invalid["payload"]["sectors"]["items"][0]["members"]["items"][1].update(patch)
            with self.assertRaises(ValueError):
                project(run, invalid, model, histories)
        next(iter(histories.values()))[-1]["as_of"] = DAY+"T16:01:00+08:00"
        with self.assertRaises(ValueError):
            project(run, receipt, model, histories)

    def test_profile_and_directional_means_do_not_infer_actual_holdings_or_flows(self):
        bars = [dict(close=10, pct=1 if i % 2 else -1, volume=100) for i in range(60)]
        bars[-1]["close"] = Decimal("10.3")
        self.assertEqual(_profile(bars, 10.3)[0], 3)
        self.assertEqual(_volume(bars)[0], 2)
        for b in bars[:30]:
            b["close"] = Decimal("10.3")
        bars[-1]["close"] = 10
        self.assertEqual(_profile(bars, 10)[0], -4)
        for b in bars[-10:]:
            if b["pct"] < 0:
                b["volume"] = 200
        self.assertEqual(_volume(bars)[0], -4)
