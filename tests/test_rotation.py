"""Isolated, fictitious market cohorts. These are not measured market results."""

from copy import deepcopy
from decimal import Decimal
import json
from unittest import TestCase

from tianshu.rotation import rotation, rotation_evidence


A, B, C = "SH:stock:609999", "SZ:stock:009997", "SZ:stock:009998"


def snapshot(today=True):
    day, prev = ("2026-07-07", "2026-07-06") if today else ("2026-07-06", "2026-07-03")
    at = day + "T15:00:00+08:00"
    values = [("11", "12.1", 500), ("11", "10.5", 750), ("9", "9.2", 1000)] if today else [
        ("10", "11", 1000), ("10", "11", 1500), ("10", "9", 2000)]
    rows = []
    for entity, (prior, close, volume) in zip((A, B, C), values):
        upper = str(Decimal(prior) * Decimal("1.1"))
        rows.append(dict(entity_id=entity, name="合成" + entity[-6:], sector="甲组" if entity in (A, B) else "乙组",
                         prior=prior, price=close, amount=str(Decimal(close) * volume), status="observe",
                         risk=[["市场", "clear", "原市场审查"]], bar=dict(
                             volume=str(volume), high=upper if entity in (A, B) else close, close=close,
                             upper_limit=upper, lower_limit=str(Decimal(prior) * Decimal(".9")))))
    run = dict(mode="synthetic", trade_date=day, as_of=at, batch_id="sample", rows=rows,
               breadth=dict(universe_size=3, qualified_observed=3, qualified_up=2, qualified_down=1,
                            qualified_flat=0),
               context=dict(sector_sizes={"甲组": 2, "乙组": 1}, membership_at=at,
                            indexes=[dict(name="宽基", close="101" if today else "100",
                                          prior="100" if today else "101"),
                                     dict(name="大盘", close="102", prior="100"),
                                     dict(name="小盘", close="99", prior="100")]))
    packet = dict(entity_id="CN:market:A", batch_id="sample", trade_date=day, known_at=at,
                  upstream="fixture-private-upstream", evidence_ref="fixture-private-proof",
                  previous_trade_date=prev, previous_streaks={A: int(today), B: int(today), C: 0},
                  index_roles={"trend": "宽基", "large": "大盘", "small": "小盘"},
                  memberships=[dict(kind="concept", name="合成题材", effective_at=at, known_at=at,
                                    members=[A, B], size=2, mainline=dict(state="active", basis="当日题材记录"))],
                  roles=[dict(kind="concept", name="合成题材", entity_id=B, role="中军", basis="原角色收盘核验")],
                  flows=[dict(scope="concept", name="合成题材", net_cny=-1000, estimated=True, basis="原估算口径")],
                  etfs=[dict(code="999998", name="合成基金", amount_cny=9999, net_cny=None,
                             estimated=False, basis="仅有交易额")])
    return run, packet


def reviewed(today=True):
    run, packet = snapshot(today)
    run["rotation_evidence"] = rotation_evidence(packet, run)
    return run


def concept(result):
    return next(s for s in result["sectors"] if s["kind"] == "concept")


def combined_fixture():
    from tests.test_chart_evidence import chart_evidence_fixture
    data, ref, scope = chart_evidence_fixture()
    context = data["market"]["context"]
    entity = data["evidence"][0]["entity_id"]
    packet = deepcopy(context)
    body = packet["payload"]
    for field in ("sector_sizes", "membership_at", "indexes"):
        body.pop(field)
    body.update(previous_trade_date=None, previous_streaks={}, index_roles=dict(trend="合成指数"),
                roles=[], memberships=[dict(kind="concept", name="合成主题", size=1, members=[entity],
                    effective_at=ref["session_close"], known_at=ref["as_of"], mainline=None)],
                flows=[dict(scope="stock", name=entity, net_cny=98000, estimated=True, basis="合成估算口径")],
                etfs=[dict(name="示例基金", code="999998", amount_cny=12345, net_cny=None, estimated=False,
                           basis="只有交易额")])
    data["market"]["rotation"] = packet
    return data, ref, scope


class RotationTests(TestCase):
    def test_bound_http_views_keep_identifiers_private(self):
        from tests import test_workbench as workbench
        c = workbench.WorkbenchTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        data, ref, permit = combined_fixture()
        bad = deepcopy(data)
        bad["market"]["rotation"]["payload"]["upstream"] = "unlicensed"
        c.ingest(bad, ref, permit, expected=1)
        c.ingest(data, ref, permit)
        with c.serve(c.db) as port:
            run, = json.loads(c.request(port))
            self.assertNotIn("rotation_evidence", run)
            row, = run["rows"]
            self.assertFalse({"book", "adjustment"} & row.keys())
            key = f"?signal={row['signal_id']}&snapshot={row['snapshot_id']}"
            facts = c.request(port, "/api/rotation" + key)
            self.assertIn("合成主题", facts)
            self.assertNotIn("unit-bars-base", facts)
            view = json.loads(facts)
            self.assertTrue(view["flows"][0]["estimated"])
            self.assertIsNone(view["etfs"][0]["net_cny"])
            query = "/api/chart" + key + "&period=day&basis="
            c.request(port, query + "unknown", expected=400)
            for basis in ("forward", "backward", "unadjusted"):
                result = c.request(port, query + basis)
                self.assertNotIn("private-", result)
                graph = json.loads(result)
                self.assertEqual(graph["basis"], basis)
                self.assertEqual(len(graph["book"]["asks"]), 5)
                self.assertEqual(graph["points"][0]["raw_close"], row["price"])
            c.request(port, "/api/rotation" + key.replace(row["snapshot_id"], "other"), expected=404)

    def test_complete_memberships_chain_volume_money_and_advancement_are_distinct(self):
        current, earlier = reviewed(), reviewed(False)
        saved = deepcopy((current, earlier))
        result = rotation(current, [current, earlier])
        self.assertEqual((current, earlier), saved)
        market = result["market"]
        self.assertEqual((market["trend_pct"], market["large_small_pp"]), ("+1.00", "+3.00"))
        self.assertEqual((market["sealed"], market["opened"], market["height"]), (1, 1, 2))
        self.assertEqual(result["series"][0]["down_limit"], 1)
        self.assertEqual(market["ladder"], [{"level": 1, "total": 2, "promoted": 1, "pct": "+50.00"}])
        self.assertEqual(market["promotion_pct"], "+50.00")
        self.assertEqual(market["volume_change_pct"], "-50.00")
        self.assertNotEqual(market["volume_change_pct"], market["amount_change_pct"])
        self.assertIn("缩量反弹", " ".join(market["facts"]))
        group = concept(result)
        self.assertEqual(group["roles"][0]["role"], "中军")
        self.assertEqual(group["diffusion_pct"], "+50.00")
        self.assertEqual(len(group["track"]), 2)
        self.assertIsNotNone(group["relative_change_pp"])
        self.assertEqual(group["volume_change_pct"], "-50.00")
        self.assertEqual(result["flows"][0]["net_cny"], "-1000")
        self.assertTrue(result["flows"][0]["estimated"])
        self.assertIsNone(result["etfs"][0]["net_cny"])
        self.assertNotIn("fixture-private", json.dumps(result, allow_nan=False))

    def test_partial_dimensions_and_one_hard_risk_never_become_zero_or_safe(self):
        run = reviewed()
        run["breadth"]["universe_size"] = 4
        run["rows"][0]["risk"] = [["市场", "block", "既有市场否决"]]
        run["rows"][1]["risk"] = []
        result = rotation(run, [reviewed(False)])
        self.assertFalse(result["market"]["complete"])
        self.assertIsNone(result["market"]["up_pct"])
        self.assertIsNone(result["market"]["sealed"])
        self.assertIsNone(result["market"]["promotion_pct"])
        self.assertIsNone(concept(result)["relative_pct"])
        self.assertEqual(result["risk"]["state"], "block")
        run["breadth"].update(qualified_observed=4, qualified_flat=1)
        result = rotation(run)
        self.assertEqual(result["market"]["up_pct"], "+50.00")
        self.assertIsNone(result["market"]["volume"])

    def test_renamed_stock_cannot_inherit_streak_or_confirm_comparable_rosters(self):
        current, previous = reviewed(), reviewed(False)
        previous["rows"][0]["name"] = "合成旧名"
        current["rotation_evidence"]["previous_streaks"].pop(A)
        result = rotation(current, [previous])
        market, group = result["market"], concept(result)
        self.assertEqual((market["sealed"], group["sealed"], len(group["track"])), (1, 1, 2))
        self.assertIn("身份延续待核", " ".join(market["facts"]))
        for field in ("height", "promotion_pct", "volume_change_pct", "amount_change_pct"):
            self.assertIsNone(market[field])
        for field in ("members_changed", "relative_change_pp", "volume_change_pct", "amount_change_pct"):
            self.assertIsNone(group[field])
        # The current dated evidence remains usable independently of the old name.
        current["rotation_evidence"]["previous_streaks"][A] = 0
        market = rotation(current, [previous])["market"]
        self.assertEqual(market["height"], 1)
        self.assertIsNone(market["promotion_pct"])

    def test_ties_missing_proof_and_composition_changes_are_not_role_or_rotation_evidence(self):
        run = reviewed()
        run["rows"][1]["amount"] = run["rows"][0]["amount"]
        self.assertIsNone(concept(rotation(run))["roles"][0]["role"])
        run["rows"][0]["bar"]["volume"] = None
        run["rows"][1]["amount"] = "8500"
        self.assertIsNone(concept(rotation(run))["roles"][0]["role"])
        prior, packet = snapshot(False)
        packet["memberships"][0]["members"] = [C, B]
        prior["rotation_evidence"] = rotation_evidence(packet, prior)
        result = rotation(reviewed(), [prior])
        self.assertIsNone(concept(result)["relative_change_pp"])
        self.assertEqual(len(concept(result)["track"]), 2)
        self.assertTrue(concept(result)["members_changed"])
        self.assertIsNone(concept(result)["volume_change_pct"])

    def test_reject_future_cross_batch_wrong_point_in_time_and_unbound_claims(self):
        run, packet = snapshot()
        scenarios = [dict(batch_id="other"), dict(previous_trade_date="2026-07-03"),
                     dict(index_roles={"large": "大盘", "small": "大盘"}),
                     dict(previous_streaks={A: True}), dict(roles=[packet["roles"][0] | {"entity_id": C}]),
                     dict(etfs=[packet["etfs"][0] | {"amount_cny": -2}]),
                     dict(flows=[packet["flows"][0] | {"estimated": "yes"}])]
        for patch in (dict(effective_at="2026-07-07T15:00:01+08:00"), dict(members=[A, A]),
                      dict(known_at="2026-07-07T15:00:01+08:00"), dict(size=1)):
            scenarios.append(dict(memberships=[packet["memberships"][0] | patch]))
        for change in scenarios:
            with self.subTest(change=change), self.assertRaises(ValueError):
                rotation_evidence(packet | change, run)

    def test_gaps_other_modes_and_ambiguous_history_do_not_extend_the_window(self):
        current, previous = reviewed(), reviewed(False)
        for history in ([], [previous | {"mode": "historical"}], [previous, previous],
                        [previous | {"as_of": "2026-07-07T15:30:00+08:00"}]):
            result = rotation(current, history)
            self.assertEqual(len(result["series"]), 1)
            self.assertIsNone(result["market"]["promotion_pct"])
            self.assertIsNone(result["market"]["amount_change_pct"])
        current["rotation_evidence"]["previous_streaks"][A] = 3
        self.assertIsNone(rotation(current, [previous])["market"]["height"])
        previous["rotation_evidence"]["previous_streaks"] = {}
        current["rotation_evidence"]["previous_streaks"][A] = 0
        self.assertIsNone(rotation(current, [previous])["market"]["promotion_pct"])
