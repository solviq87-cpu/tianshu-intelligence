"""Synthetic close-only receipts. No external source, state or permissions."""

from copy import deepcopy
from datetime import date
import unittest

from tianshu.pipeline import _fingerprint
from tianshu.wash_pool import wash_pool_projection
from tests.test_wash import wash_fixture


def wash_market(size=1, *, count=80, prior=None):
    rows, order, samples = [], [], {}
    for n in range(size):
        row, history, features, stamps = wash_fixture(count=count)
        key = f"SZ:stock:{9999-n:06d}"
        row.update(entity_id=key, snapshot_id=_fingerprint([key, stamps]), pct="+0.00")
        for bar in history:
            bar["entity_id"] = key
        features["wash"]["entity_id"] = key
        samples[key] = history, features
        rows.append(row)
        order.append(dict(entity_id=key, sector=row["sector"], pct=0))
    run = dict(**stamps, batch_id="unit-batch", mode="historical", rows=list(reversed(rows)),
               breadth=dict(universe_size=size, qualified_observed=size))
    at = stamps["as_of"]
    continuity = dict(kind="continue" if prior else "origin", known_at=at, evidence_ref="private-start",
                      previous_digest=prior["digest"] if prior else None)
    sector = dict(sector=row["sector"], code="sector-1", seals=[], net_cny=1000,
                  method="vendor-order-size-estimate", source_time=at, received_time=at)
    p = dict(entity_id="CN:market:A", batch_id=run["batch_id"], trade_date=run["trade_date"],
             mode=run["mode"], upstream="unit-source", known_at=at, evidence_ref="private-market",
             current_seals=dict(count=0, items=[]), universe_count=size, observed_count=size,
             continuity=continuity, source_order=dict(count=size, items=order),
             sector_funds=dict(count=1, items=[sector]))
    packet = dict(schema_version=0, source="unit-local", entity_id=p["entity_id"], payload=p,
                  quality="available", source_time=at, received_time=at)
    return run, packet, samples


def project(case, previous=False):
    run, packet, samples = case
    def member(row, why):
        return dict(entity_id=row["entity_id"], reasons=why)
    values, notes, journal = wash_pool_projection(run, packet, samples=samples, member=member, previous=previous)
    return (*values["洗盘观察"], notes["洗盘观察"], journal)


class WashPoolTests(unittest.TestCase):
    def test_single_pool_cannot_accept_impossible_cashflows_without_a_second_scan(self):
        for patch in ({"main_net_cny": -2_000_000}, {"main_net_cny": 200_000_001},
                      {"super_net_cny": -200_000_001}, {"big_net_cny": 200_000_001},
                      {"main_pct": 101}, {"main_net_cny": 0}, {}):
            case = wash_market()
            bars, features = next(iter(case[2].values()))
            proof = features["wash"]
            proof.update(patch)
            proof["flow_history"][-1]["main_net_cny"] = proof["main_net_cny"]
            if not patch:
                proof["flow_history"][-6]["main_net_cny"] = -200_000_001
            with self.subTest(patch=patch), self.assertRaisesRegex(ValueError, "方向|超出"):
                project(case)
        case = wash_market()
        bars, features = next(iter(case[2].values()))
        bars[-6]["amount"] = None
        self.assertIsNone(project(case)[-1])

    def test_sudden_drawdown_follows_the_original_member_without_changing_rank(self):
        from tianshu.wash import wash_evidence

        for peak in (114, 116, 118):
            case = wash_market()
            run, _, samples = case
            row, = run["rows"]
            bars, features = samples[row["entity_id"]]
            previous = 100
            for bar, price in zip(bars[-10:], [100, 105, 111, peak, 110, 105, 102, 101, 100, 100]):
                bar.update(prior=str(previous), open=str(price), close=str(price), high=str(price + 1),
                           low=str(price - 1), amount=str(price * 2_000_000), upper_limit=str(round(previous * 1.1, 2)))
                previous = price
            fact = wash_evidence(row, bars, features, trade_date=run["trade_date"], as_of=run["as_of"])
            features["wash_fact"] = fact
            active, _, _, _ = project(case)
            if peak == 118:
                self.assertFalse(active)  # Existing trend veto still wins.
                continue
            member, = active
            self.assertEqual((fact["shape"], fact["score"], member["formal"]), ("吸筹", 4, False))
            self.assertIn("第 1 位", "".join(member["reasons"]))
            self.assertEqual("warning" in fact, peak == 116)
            if peak == 116:
                self.assertIn(fact["warning"], member["reasons"])
                self.assertIn("16.0%，至今回撤 13.8%", fact["warning"])

    def test_original_order_amount_budget_and_final_rank(self):
        case = wash_market(32)
        order = list(case[2])
        # Last security in the source order enters the first thirty on amount.
        case[0]["rows"][0]["amount"] = case[2][order[-1]][0][-1]["amount"] = "201000000"
        proof = case[2][order[17]][1]["wash"]
        proof["main_net_cny"] = proof["flow_history"][-1]["main_net_cny"] = 7_000_000
        active, gaps, notes, journal = project(case)
        self.assertEqual(gaps, 0)
        self.assertEqual(journal["scanned"], [order[-1]] + order[:29])
        self.assertEqual([r["entity_id"] for r in active], [order[17], order[-1]] + order[:10])
        self.assertTrue(all(r["active"] and not r["formal"] for r in active))
        self.assertNotIn("private-", str([active, notes, journal]))
        case[0]["rows"][0]["status"] = "blocked"
        self.assertIsNone(project(case)[-1])

    def test_scope_time_and_funding_must_match(self):
        for field in ("source_order", "sector_funds", "current_seals"):
            case = wash_market()
            case[1]["payload"][field]["count"] += 1
            self.assertIsNone(project(case)[-1])
        case = wash_market()
        case[0]["breadth"]["qualified_observed"] = 0
        self.assertIsNone(project(case)[-1])
        case[0]["breadth"]["qualified_observed"] = 1
        p = case[1]["payload"]
        fund = p["sector_funds"]["items"][0]
        fund["source_time"] = p["trade_date"] + "T15:04:44+08:00"
        self.assertIsNone(project(case)[-1])
        fund["source_time"] = p["trade_date"] + "T15:04:45+08:00"
        self.assertIsNotNone(project(case)[-1])
        key = next(iter(case[2]))
        history, features = case[2][key]
        features["wash"]["sector_hot"] = False
        with self.assertRaises(ValueError):
            project(case)
        features["wash"]["sector_hot"] = True
        del history[-2]["amount"]
        self.assertIsNone(project(case)[-1])

    def test_only_trusted_adjacent_history_no_reset_or_replay(self):
        case = wash_market()
        self.assertIsNone(project(case, None)[-1])
        prior = project(case)[-1]
        with self.assertRaises(ValueError):
            project(case, prior)
        self.assertIsNone(project(wash_market(count=82, prior=prior), prior)[-1])
        next_case = wash_market(count=81, prior=prior)
        self.assertIsNone(project(next_case, False)[-1])
        for field in ("mode", "records"):
            corrupted = deepcopy(prior)
            corrupted[field] = "daily" if field == "mode" else {}
            with self.assertRaises(ValueError):
                project(next_case, corrupted)
        fresh = project(next_case, prior)[-1]
        self.assertEqual(fresh["previous_digest"], prior["digest"])
        self.assertNotEqual(fresh["digest"], prior["digest"])
        key = next(iter(next_case[2]))
        next_case[1]["payload"]["source_order"]["items"][0]["pct"] = 1
        with self.assertRaises(ValueError):
            project(next_case, prior)
        next_case[1]["payload"]["source_order"]["items"][0]["pct"] = 0
        history = next_case[2][key][0]
        history[-2]["volume"] = "2000001"
        with self.assertRaises(ValueError):
            project(next_case, prior)
        history[-2]["volume"] = "2000000"
        next_case[2][key][1]["wash"]["negative_news"] = True
        no_hits, gaps, _, journal = project(next_case, prior)
        self.assertEqual((no_hits, gaps), ([], 0))
        self.assertEqual(journal["scanned"], [key])

    def test_candidate_withdrawal_and_expiry_of_frozen_support(self):
        for weekday in (1, 4):
            count = 80
            while date.fromisoformat(wash_fixture(count=count)[3]["trade_date"]).weekday() != weekday:
                count += 1
            case = wash_market(count=count)
            key = next(iter(case[2]))
            for bar in case[2][key][0][-6:-1]:
                bar.update(high="102", low="99", volume="1000000", amount="100000000")
            for bar in case[2][key][0][-4:]:
                bar["low"] = "100"
            case[2][key][0][-1].update(volume="5000000", amount="500000000")
            case[0]["rows"][0]["amount"] = "500000000"
            prior = project(case)[-1]
            before = deepcopy(prior)
            self.assertEqual(prior["records"][key]["state"], "repair_candidate")
            after = wash_market(count=count+1, prior=prior)
            history = after[2][key][0]
            history[-7:-1] = deepcopy(case[2][key][0][-6:])
            # A higher last low allows a different support after the 72h deadline.
            history[-1]["low"] = "100"
            active, gaps, _, current = project(after, prior)
            self.assertEqual(prior, before)
            self.assertEqual((active, gaps), ([], 0))
            record = current["records"][key]
            self.assertEqual(record["lifecycle"], "invalidated")
            self.assertEqual(record["levels"]["support"], "100.0" if weekday == 4 else "99.0")


if __name__ == "__main__":
    unittest.main()
