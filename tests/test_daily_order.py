"""Synthetic raw bars for the daily pool projections. No archived ranks or alerts."""

from decimal import Decimal as D
from unittest import TestCase

from tianshu.daily_patterns import QuantRanks
from tianshu.facts import _previous
from tianshu.pools import analyze_patterns, project_pools
from tests.test_pools import DAY, CUT


def market():
    days = [DAY]
    while len(days) < 90:
        days.append(_previous(days[-1]))
    for i, (name, cap, count, flow) in enumerate((
        ("合成甲", 900, 8, 5), ("合成乙", 68, 6, 9), ("合成丙", 60, 6, 18),
        ("合成银行", 80, 5, 30), ("ST合成", 70, 7, 10), ("合成丁", 60, 4, -6),
        ("合成戊", 80, 0, 20), ("合成己", 70, 3, 60),
    ), 1):
        key = f"SZ:stock:{i:06d}"
        bars = []
        prior = D(10)
        for j, day in zip(range(89, -1, -1), reversed(days)):
            close = prior
            if i == 8 and j in (39, 35):
                close = D(11)
            if i == 8 and j in (38, 34):
                close = D(10)
            if j < count:
                close = prior + (D(".45") if i == 8 and j == 0 else D(".10"))
            if i == 7 and j < 4:
                close = (prior * D("1.1")).quantize(D(".01"))
            volume = (2_000_000 if i == 8 else 500_000) if not j else 1_000_000
            bars.append(dict(entity_id=key, trade_date=day, open=str(prior), close=str(close),
                             high=str(close if i == 7 else max(close, prior) + D(".03")),
                             low=str(min(close, prior)-D(".03")), prior=str(prior), limit_pct="10",
                             amount=str(close * volume), turnover="6" if i == 8 and not j else "4", volume=volume))
            prior = close
        last = bars[-1]
        row = dict(entity_id=key, signal_id="daily-"+key, name=name, sector="合成板块"+str(i),
                   price=last["close"], prior=last["prior"], amount=last["amount"], turnover=last["turnover"],
                   source_time=DAY+"T15:00:00+08:00", status="eligible", reasons=[])
        f = dict(float_cap_cny=cap*100_000_000, main_inflow_3d_cny=flow*10_000, main_inflow_cny=flow*3_000,
                 sector_limit_count=int(i == 7), sector_pct=2, streak=4 if i == 7 else 0,
                 auction_price=last["open"], auction_amount_cny=500_000,
                 auction_minutes=[dict(time=t, price=str(D(last["open"]) + (D(".01") if t != "09:25" else 0)), volume=v)
                                  for t, v in (("09:19", 100), ("09:23", 110), ("09:25", 200))],
                 seal_amount_cny=1_000_000 if i == 7 else 0, breaks=0, whale=False, lhb_net_cny=0)
        yield row, bars, f


def calculate():
    ranks = QuantRanks()
    rows = []
    for row, bars, f in market():
        patterns = analyze_patterns(row, bars, f, as_of=CUT, trade_date=DAY, ranks=ranks)
        rows.append(row | {"patterns": patterns})
    run = dict(rows=rows, trade_date=DAY, mode="synthetic", batch_id="example", as_of=CUT,
               breadth=dict(universe_size=len(rows), qualified_observed=len(rows)))
    ranks.finish(run, None)
    return rows, {p["name"]: p["members"] for p in project_pools(run)}


class DailyOrderTests(TestCase):
    def test_raw_inputs_only_original_membership_ranking_and_adjustments(self):
        rows, pools = calculate()

        def order(name):
            return [int(r["entity_id"][-6:]) for r in pools[name]]

        self.assertEqual(order("量化发现"), [8, 7, 6, 4, 2, 3, 1])
        self.assertEqual(pools["量化发现"], pools["全部命中"])
        first = pools["量化发现"][0]
        self.assertEqual((first["hits"], first["profile"], first["volume"]), (4, 2, 0))
        self.assertAlmostEqual(float(first["raw_score"]), 86.41176470588235)
        self.assertNotIn("smoothed_score", first)
        self.assertEqual(order("十四条件"), [2, 3, 4, 6, 8])
        # Six observations remain true for the ST row, but it cannot be ranked.
        self.assertEqual(sum(p["hit"] is True for p in rows[4]["patterns"]
                             if p["group"] == "十四条件"), 6)
        self.assertEqual(order("趋势轨道"), [8, 4, 3, 2, 1])
        self.assertEqual(order("稳态上行"), [1, 2, 3, 4, 6, 8])
        self.assertEqual(order("小阳线"), [3, 2, 1])
        self.assertEqual([m["trend_score"] for m in pools["趋势轨道"]], [100]*5)
        points = [p["kdj_points"] + p["volume_points"] for row in rows for p in row["patterns"]
                  if p["name"] == "趋势轨道" and p["hit"]]
        self.assertEqual(points, [-4, -4, -4, -4, 6])

        key = rows[-1]["entity_id"]
        stamp = DAY+"T15:18:00+08:00"
        prior = dict(entity_id=key, origin="initial", at=stamp, known_at=stamp, ema=None, evidence_ref="origin")
        run = dict(rows=rows, trade_date=DAY, mode="synthetic", batch_id="example", as_of=CUT)
        rows[-1].update(status="blocked", reasons=["公告硬风险"])
        view = project_pools(run, quant_priors={key: prior})
        hit = next(p for p in view if p["name"] == "量化发现")["members"][0]
        self.assertEqual((hit["smoothed_score"], hit["status"], hit["formal"]), (86, "blocked", False))
        self.assertIn("公告硬风险", hit["reasons"])
        with self.assertRaises(ValueError):
            project_pools(run, quant_priors={key: prior | {"known_at": CUT}})

    def test_reversal_channel_volatility_is_shared_with_small_candles(self):
        row, bars, features = list(market())[2]
        # Several swings disqualify the gentle path. The last bar meets the V path.
        for offset in (-20, -18):
            bars[offset].update(high="10.63", close="10.60", amount="10600000")
            bars[offset+1].update(prior="10.60", open="10.60", high="10.63")
        bars[-1].update(close="11.06", high="11.09", low="9.95", turnover="8", volume=2000000,
                        amount="22120000")
        row.update(price="11.06", turnover="8", amount="22120000")
        patterns = analyze_patterns(row, bars, features, as_of=CUT, trade_date=DAY)
        trend = {p["name"]: p for p in patterns if p["group"] == "趋势"}
        self.assertEqual(trend["趋势轨道"]["channel"], "V反")
        self.assertTrue(trend["小阳线"]["hit"])
        self.assertFalse(trend["稳态上行"]["hit"])
