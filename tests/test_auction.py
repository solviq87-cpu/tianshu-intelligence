"""Derived from hand-calculated synthetic observations only."""

from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from unittest import TestCase

from tianshu.auction import (auction_projection, opening_ranking, smooth_score,
                             _composite, _Missing, _roles, _strength)
from tianshu.pipeline import _scheduled_closure
from tianshu.pools import _member


DAY = "2026-12-29"
NAME = "竞价共振"


def at(hm):
    return f"{DAY}T{hm}:00+08:00"


def stock(index):
    return f"SH:stock:60{index:04d}"


def listed(items):
    return dict(count=len(items), items=items)


def previous(key, ema):
    return dict(entity_id=key, at=at("15:00"), known_at=at("15:00"), ema=ema,
                origin="intraday", evidence_ref="synthetic-state")


def example(n=2):
    days, day = [], date.fromisoformat(DAY)
    while len(days) < 60:
        if not _scheduled_closure(day):
            days.insert(0, day.isoformat())
        day -= timedelta(days=1)
    rows, inputs, tape, order, histories = [], [], [], [], {}
    for i in range(n):
        key, title = stock(i), f"合成股{i}"
        opening, close = (Decimal("10.2"), "10.2") if i == 0 else (10, "9.8")
        history = []
        for j, d in enumerate(days):
            price = close if j == 59 else "10" if j % 2 == 0 else "9.9"
            prior = history[-1]["close"] if history else "9.9"
            history.append(dict(trade_date=d, entity_id=key, price_basis="unadjusted", close=price,
                                open=str(opening) if j == 59 else prior, high="10.3", low="9.7", prior=prior,
                                volume=1000000, amount=10000000, upper_limit="11", float_cap_cny=4000000000))
        histories[key] = history
        rows.append(dict(entity_id=key, name=title, sector="样本板块", signal_id=f"s{i}", status="observe",
                         reasons=["仅合成"], source_time=at("15:00"), received_time=at("15:01"),
                         price=close, prior="10", pct="+2.00" if not i else "-2.00", amount="10000000",
                         bar=history[-1].copy()))
        match = dict(observation_id=f"tick-{i}", price=str(opening), source_time=at("09:25"),
                     received_time=at("09:26"), source="synthetic")
        tape.append(dict(entity_id=key, name=title, sector="样本板块", prior="10", auction=dict(matched=match)))
        points = [dict(at=at(hm), known_at=at("09:26"), price=10, high=10)
                  for hm in ("09:15", "09:19", "09:20", "09:24")]
        inputs.append(dict(entity_id=key, observation_id=f"tick-{i}", listed_date="2020-01-02",
                           amount_cny=opening*10000, volume_shares=10000, main_net_cny=opening*1000,
                           main_pct=10, float_cap_cny=4000000000, minutes=points if not i else None))
        order.append(dict(entity_id=key, prior=previous(key, 72 if not i else 23)))
    flows = [dict(trade_date=d, main_net_cny=2000000000, known_at=f"{d}T15:01:00+08:00") for d in days[-5:]]
    base = dict(mode="synthetic", trade_date=DAY, batch_id="batch")
    run = dict(base, as_of=at("16:00"), rows=rows, breadth=dict(qualified_observed=n, universe_size=n))
    session = dict(base, as_of=at("15:20"), rows=tape)
    data = dict(base, entity_id="CN:market:A", upstream="synthetic", evidence_ref="sample", known_at=at("15:40"),
                current_seals=listed([]), captured_at=at("09:27"), opening=listed(inputs),
                prior_seals=dict(trade_date=days[-2], known_at=at("09:00"), seals=listed([])),
                universe_count=n, observed_count=n, source_order=listed(order),
                sectors=listed([dict(name="样本板块", flows=flows)]))
    packet = dict(schema_version=0, entity_id="CN:market:A", source="synthetic-feed", quality="available",
                  source_time=at("15:30"), received_time=at("15:31"), payload=data)
    return run, packet, session, histories


def result(run, packet, tape, histories):
    data, details = auction_projection(run, packet, member=_member, session=tape, histories=histories)
    return (*data[NAME], details[NAME])


class Auction(TestCase):
    def test_shared_ema_exact_expiry_and_ledger_provenance(self):
        key = stock(0)
        prior = previous(key, 20)
        self.assertIsNone(smooth_score(70, key, at("15:30"), None))
        self.assertEqual(smooth_score(70, key, at("15:30"), prior), dict(score=48, ema="47.5"))
        expired = f"{DAY}T15:30:00.001+08:00"
        self.assertEqual(smooth_score(70, key, expired, prior)["score"], 70)
        root = prior | {"origin": "initial", "ema": None}
        self.assertEqual(smooth_score(70, key, at("15:30"), root)["score"], 70)
        for change in (dict(origin="unknown"), dict(ema=None), dict(ema=101), dict(ema=Decimal("1.11")), dict(known_at=at("15:30")), dict(entity_id=stock(1)),
                       dict(evidence_ref=""), dict(origin="initial"), dict(at=f"{DAY}T15:00:00.000001+08:00")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                smooth_score(70, key, at("15:30"), prior | change)

    def test_quantile_penalty_roles_and_negative_flow_drawdown(self):
        def points(q, reversal=False):
            return _strength(8, q, 10, 1, reversal, None, 4_000_000_000)
        self.assertEqual([points(q) for q in (0, .01, .05, .0501, .15, .35)], [57, 52, 46, 32, 26, 20])
        self.assertEqual(points(.05, True), 24)
        roles = _roles([("a", "板块", 1, 7), ("b", "板块", 2, 2), ("c", "板块", 2, 3), ("d", "板块", 1, 6)])
        self.assertEqual([roles[k][0] for k in "abcd"], ["中军", "龙二", "龙头", "跟风"])
        self.assertEqual(_composite(None, 5, [0, 0, -2, -3, -1], -2, roles["c"]), 15)

    def test_open_and_sector_routes_keep_original_signal_and_status(self):
        data = example()
        before = deepcopy(data)
        rows, missing, _ = result(*data)
        self.assertEqual(before, data)
        self.assertEqual(([r["signal_id"] for r in rows], missing), (["s0", "s1"], 0))
        self.assertIn("强势分 62", rows[0]["reasons"][0])
        self.assertIn("调整后 72", rows[0]["reasons"][2])
        self.assertIn("仅强板块", rows[1]["reasons"][0])
        self.assertIn("调整后 21", rows[1]["reasons"][2])
        self.assertTrue(all(not r["formal"] and r["status"] == "observe" for r in rows))
        data[3][stock(0)].append(dict(trade_date="2026-12-30", close="9999"))
        self.assertEqual(result(*data)[0], rows)
        data[3][stock(0)][-3]["as_of"] = at("09:28")
        with self.assertRaises(ValueError):
            result(*data)
        data[3][stock(0)][-3].pop("as_of")
        data[0]["rows"][0].update(status="blocked", reasons=["公告硬风险"])
        rows, _, meta = result(*data)
        self.assertEqual([m["signal_id"] for m in rows], ["s1"])
        self.assertIn("公告硬风险", meta["inactive"][0]["reasons"])

    def test_sector_order_recomputed_from_raw_closing_flows(self):
        run, packet, tape, histories = example(4)
        data = packet["payload"]
        groups = []
        for i, (row, live) in enumerate(zip(run["rows"], tape["rows"])):
            name = f"样本板块{i}"
            row["sector"] = live["sector"] = name
            group = deepcopy(data["sectors"]["items"][0])
            group["name"] = name
            group["flows"][-1]["main_net_cny"] += i * 100_000_000
            groups.append(group)
        data["sectors"] = listed(groups)
        members, gaps, _ = result(run, packet, tape, histories)
        self.assertEqual(gaps, 0)
        self.assertIn("板块第 4", members[0]["reasons"][1])
        groups.reverse()
        self.assertEqual(result(run, packet, tape, histories)[0], members)
        groups[0]["flows"][-1]["main_net_cny"] = None
        self.assertEqual(result(run, packet, tape, histories)[:2], ([], 4))
        groups[0]["flows"][-1].update(main_net_cny=1, known_at=at("16:00"))
        with self.assertRaises(ValueError):
            result(run, packet, tape, histories)

    def test_original_top_twenty_cut_before_profile_adjustment(self):
        data = example(21)
        data[3][stock(20)] = data[3][stock(20)][-5:]
        rows, missing, _ = result(*data)
        self.assertEqual(([m["signal_id"] for m in rows], missing), ([f"s{i}" for i in range(20)], 0))
        order = data[1]["payload"]["source_order"]["items"]
        order[1], order[20] = order[20], order[1]
        self.assertEqual(result(*data)[:2], ([], 21))

    def test_missing_dependencies_are_not_zeros_and_conflicts_are_rejected(self):
        run, packet, tape, histories = example()
        data = packet["payload"]
        for change in (dict(opening=None), dict(observed_count=1), dict(prior_seals=None), dict(sectors=listed([]))):
            self.assertEqual(result(run, packet | {"payload": data | change}, tape, histories)[:2], ([], 2))
        entry = data["opening"]["items"][0]
        for field, value in (("observation_id", "wrong"), ("amount_cny", 1), ("main_pct", 9), ("listed_date", "2027-01-01")):
            old, entry[field] = entry[field], value
            with self.subTest(field=field), self.assertRaises(ValueError):
                result(run, packet, tape, histories)
            entry[field] = old
        for change in (dict(mode="historical"), dict(captured_at=at("09:30")), dict(captured_at=at("09:25"))):
            with self.subTest(change=change), self.assertRaises(ValueError):
                result(run, packet | {"payload": data | change}, tape, histories)
        original = tape["rows"][0].pop("auction")
        tape["rows"][0]["auction"] = dict(indicative=original["matched"])
        self.assertEqual(result(run, packet, tape, histories)[:2], ([], 2))
        tape["rows"][0]["auction"] = original
        data["source_order"]["items"][0]["prior"] = None
        self.assertEqual(result(run, packet, tape, histories)[:2], ([], 2))


def opening_inputs(n=2):
    _, packet, tape, bars = example(n)
    data = {k: packet["payload"][k] for k in ("trade_date", "captured_at", "opening", "prior_seals")}
    return data, {r["entity_id"]: r for r in tape["rows"]}, {k: v[:-1] for k, v in bars.items()}


class OpeningRanking(TestCase):
    def test_independent_opening_is_stable_and_agrees_with_the_later_score(self):
        data, live, history = opening_inputs()
        before = deepcopy((data, live, history))
        first, = opening_ranking(data, live, history)
        self.assertEqual(before, (data, live, history))
        self.assertEqual(first[0], stock(0))
        self.assertTrue(all(isinstance(s, str) for s in first[1]))
        self.assertIn(result(*example())[0][0]["reasons"][0], first[1][0])
        self.assertNotIn("tick-", str(first[1]))
        # Both trades have the same price and amount. The supplied order
        # resolves amount ties, including the higher quantile for the first.
        a, b = data["opening"]["items"]
        b.update(amount_cny=a["amount_cny"], main_net_cny=a["main_net_cny"], minutes=a["minutes"])
        live[stock(1)]["auction"]["matched"]["price"] = "10.2"
        data["opening"]["items"].reverse()
        ranking = opening_ranking(data, live, history)
        self.assertEqual([k for k, _ in ranking], [stock(1), stock(0)])
        self.assertIn("强势分 62", ranking[0][1][0])
        self.assertIn("强势分 39", ranking[1][1][0])

    def test_roles_are_independent_of_tie_order_and_do_not_assign_unearned_points(self):
        tied = [("a", "板块", 3, 8), ("b", "板块", 3, 8), ("c", "板块", 2, 7),
                ("d", "板块", 1, 7), ("e", "板块", 1, 6)]
        roles = _roles(tied)
        self.assertEqual(roles, _roles(tied[::-1]))
        self.assertEqual([roles[k][0] for k in "abcde"], [None, None, None, None, "跟风"])
        with self.assertRaisesRegex(_Missing, "角色待核"):
            _composite(None, 1, [1]*5, 4, roles["d"])
        data, live, history = opening_inputs(2)
        seals = []
        for k in history:
            history[k][-1].update(upper_limit="10")
            seals.append(dict(entity_id=k, sector="样本板块", streak=2, amount_cny=10000000))
        for order in (seals, seals[::-1]):
            data["prior_seals"]["seals"] = listed(order)
            with self.assertRaisesRegex(_Missing, "角色待核"):
                opening_ranking(data, live, history)

    def test_only_previous_seal_role_and_observed_reversal_affect_strength(self):
        data, live, history = opening_inputs(1)
        previous_bar = history[stock(0)][-1]
        previous_bar.update(upper_limit="10")
        entry = dict(entity_id=stock(0), sector="样本板块", streak=2, amount_cny=10000000)
        data["prior_seals"]["seals"] = listed([entry])
        _, reasons = opening_ranking(data, live, history)[0]
        self.assertIn("强势分 77", reasons[0])
        self.assertIn("龙头", reasons[-1])
        data["opening"]["items"][0]["minutes"][0].update(high="10.6")
        _, reasons = opening_ranking(data, live, history)[0]
        self.assertIn("强势分 55", reasons[0])
        self.assertIn("回落", reasons[-1])
        entry["amount_cny"] -= 1
        with self.assertRaises(ValueError):
            opening_ranking(data, live, history)

    def test_missing_match_order_history_or_cash_cannot_prove_zero(self):
        data, live, history = opening_inputs()
        self.assertEqual(opening_ranking(data, {k: r | {"name": "ST样本"} for k, r in live.items()}, history), [])
        for field in ("amount_cny", "volume_shares", "main_pct", "minutes"):
            partial = deepcopy(data)
            partial["opening"]["items"][0][field] = None
            with self.subTest(field=field), self.assertRaises(_Missing):
                opening_ranking(partial, live, history)
        with self.assertRaises(_Missing):
            opening_ranking(data, live, {stock(0): history[stock(0)]})
        with self.assertRaises(_Missing):
            opening_ranking(data | {"opening": listed(data["opening"]["items"][:1])}, live, history)
        auction = live[stock(0)]["auction"]
        auction["indicative"] = auction.pop("matched")
        with self.assertRaises(_Missing):
            opening_ranking(data, live, history)

    def test_reject_later_bar_future_receipt_and_wrong_source(self):
        data, live, history = opening_inputs(1)
        for change in (dict(source_time=at("09:24")), dict(received_time=at("09:28")),
                       dict(price="10.3"), dict(observation_id="different")):
            altered = deepcopy(live)
            altered[stock(0)]["auction"]["matched"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                opening_ranking(data, altered, history)
        for change in (dict(entity_id=stock(1)), dict(price_basis="qfq"), dict(as_of=at("09:28")),
                       dict(trade_date=DAY), dict(close="9.99")):
            altered = deepcopy(history)
            altered[stock(0)][-1].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                opening_ranking(data, live, altered)
