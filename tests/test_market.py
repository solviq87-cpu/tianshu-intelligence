"""Local, fictional sources for the market and chart contract."""
import json
import unittest

from tianshu.market import overview
from tianshu.pipeline import analyze
from tests import test_workbench as workbench
from tests.test_workbench import AS_OF, fixture


def market_fixture():
    data, ref, scope = fixture(day="2020-01-02")
    def packet(identity, **fields):
        return dict(schema_version=0, entity_id=identity, source="unit-bars", quality="available",
                    source_time=ref["session_close"], received_time=ref["as_of"], payload=dict(
                        entity_id=identity, trade_date=scope["trade_date"], batch_id=ref["batch_id"],
                        upstream="unit-bars-base", evidence_ref="private-market-index",
                        known_at=ref["as_of"], **fields))
    scope["sources"].extend(["unit-bars", "unit-bars-base"])
    stock, = data["evidence"]
    stock["amount"] = 5100000
    units = dict(currency="CNY", volume_unit="share", price_basis="unadjusted")
    stock["bar"] = packet(stock["entity_id"], **units, open=101, high=103, low=99, close=102,
                          volume=50000, upper_limit=103, lower_limit=97, total_cap_cny=10**10,
                          float_cap_cny=6*10**9)
    bars = [dict(end=f"2020-01-02T09:{31+i:02d}:00+08:00", open=101, high=103, low=100,
                 close=102, volume=10, amount=1020) for i in range(5)]
    stock["minutes"] = packet(stock["entity_id"], **units, trade_status="traded", bars=bars)
    data["market"]["context"] = packet("CN:market:A", membership_at=ref["session_close"],
        sector_sizes={"测试板块": 5}, indexes=[dict(name="合成指数", close=1001, prior=1000, amount_cny=None)])
    return data, ref, scope


class MarketTests(unittest.TestCase):
    def test_exact_daily_shares_and_turnover_must_allow_each_distinct_price(self):
        data, ref, scope = market_fixture()
        stock, = data["evidence"]
        del stock["minutes"]
        stock["bar"]["payload"].update(open=100, high=102, low=99, close=102, volume=50_000)
        for amount in (4_950_004, 5_099_995):
            stock["amount"] = amount
            run = analyze(data, ref, AS_OF, scope)
            self.assertEqual(run["rows"][0]["amount"], str(amount))
        for amount in (4_950_003, 5_099_996, 5_100_000):
            stock["amount"] = amount
            with self.subTest(amount=amount), self.assertRaisesRegex(ValueError, "四价"):
                analyze(data, ref, AS_OF, scope)

    def test_original_denominator_is_not_implied_by_partial_rows(self):
        data, ref, scope = market_fixture()
        run = analyze(data, ref, AS_OF, scope)
        group, = overview(run)["sectors"]
        self.assertEqual((group["count"], group["size"], group["leader"]), (1, 5, None))
        self.assertEqual((group["opened"], group["sealed"]), (1, 0))
        self.assertEqual(run["context"]["indexes"][0]["pct"], "+0.10")
        row = run["rows"][0]
        twin = row | {"entity_id": "SZ:stock:990010", "amount": None}
        result = overview(run | {"rows": [row, twin]})
        self.assertIsNone(result["leader"])
        self.assertIsNone(result["amount"])

    def test_unauthorized_and_conflicting_additions_are_refused(self):
        for target, patch in (("bar", {"close": 101}), ("bar", {"float_cap_cny": 10**12}),
                              ("bar", {"volume_unit": "lot"}), ("bar", {"volume": 2}),
                              ("minutes", {"trade_date": "2020-01-03"}),
                              ("context", {"sector_sizes": {"测试板块": 0}}),
                              ("context", {"membership_at": "2020-01-02T15:07:00+08:00"}),
                              ("context", {"membership_at": "2020-01-02T16:00:00+08:00"})):
            data, ref, scope = market_fixture()
            owner = data["market"] if target == "context" else data["evidence"][0]
            owner[target]["payload"].update(patch)
            with self.subTest(target=target, patch=patch), self.assertRaises(ValueError):
                analyze(data, ref, AS_OF, scope)
        data, ref, scope = market_fixture()
        scope["sources"].remove("unit-bars-base")
        with self.assertRaises(ValueError):
            analyze(data, ref, AS_OF, scope)

    def test_limits_without_percentage_must_agree_with_applicable_reference(self):
        for prior in (104, 96):
            data, ref, scope = market_fixture()
            quote, = data["observations"]
            ref["reference_closes"][quote["entity_id"]] = prior
            quote["payload"]["reference_close_cny"] = prior
            with self.subTest(prior=prior), self.assertRaisesRegex(ValueError, "日线限价"):
                analyze(data, ref, AS_OF, scope)
            bar = data["evidence"][0]["bar"]["payload"]
            del bar["upper_limit"], bar["lower_limit"]
            summary = overview(analyze(data, ref, AS_OF, scope))
            self.assertIsNone(summary["sealed"])
            self.assertIsNone(summary["down_limit"])

    def test_http_chart_is_bound_to_a_frozen_signal(self):
        c = workbench.WorkbenchTests()
        c.setUp()
        self.addCleanup(c.doCleanups)
        c.ingest(*market_fixture())
        with c.serve(c.db) as port:
            body = c.request(port)
            self.assertNotIn("private-market-index", body)
            self.assertNotIn("unit-bars-base", body)
            self.assertNotIn('"minutes"', body)
            row = json.loads(body)[0]["rows"][0]
            def path(period):
                return f"/api/chart?signal={row['signal_id']}&snapshot={row['snapshot_id']}&period={period}"
            bar, = json.loads(c.request(port, path("5m")))["points"]
            self.assertEqual((bar["count"], bar["volume"], bar["close"]), (5, "50", "102"))
            c.request(port, path("day").replace(row["snapshot_id"], "wrong"), expected=404)
            c.request(port, path("60m")+"&period=day", expected=400)
            follow = f"/api/session?signal={row['signal_id']}&snapshot={row['snapshot_id']}"
            evidence = json.loads(c.request(port, follow))
            self.assertEqual(evidence["entity_id"], row["entity_id"])
            self.assertEqual(evidence["picked"], row["price"])
            self.assertIsNone(evidence["close"])
            c.request(port, follow.replace(row["snapshot_id"], "wrong"), expected=404)
