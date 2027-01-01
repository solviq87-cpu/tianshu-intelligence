"""Synthetic raw bars for the daily pool projections. No archived ranks or alerts."""

from decimal import Decimal as D
import json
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
    def test_trend_missing_volume_does_not_become_a_neutral_score(self):
        row, bars, features = next(market())

        def rules():
            return {p["name"]: p for p in analyze_patterns(
                row, bars, features, as_of=CUT, trade_date=DAY)}

        complete = rules()
        self.assertTrue(complete["趋势轨道"]["hit"])
        for value in (None, "absent"):
            with self.subTest(value=value):
                original = bars[-10].pop("volume", None)
                if value is None:
                    bars[-10]["volume"] = None
                missing = rules()
                trend = missing["趋势轨道"]
                self.assertIsNone(trend["hit"])
                self.assertIn("缺近 20 日成交量", "、".join(trend["reasons"]))
                self.assertNotIn("trend_score", trend)
                self.assertNotIn("volume_points", trend)
                self.assertEqual(missing["稳态上行"], complete["稳态上行"])
                self.assertEqual(row["status"], "eligible")
                bars[-10]["volume"] = original
        self.assertEqual(rules(), complete)

    def test_trend_volume_window_and_numeric_semantics(self):
        for offset in (-1, -20, -21):
            for value in (None, 0, "0"):
                row, bars, features = next(market())
                bars[offset]["volume"] = value
                patterns = analyze_patterns(row, bars, features, as_of=CUT, trade_date=DAY)
                # Exercise the same JSON null/number representation as the archive.
                restored = json.loads(json.dumps(patterns, allow_nan=False))
                trend = next(p for p in restored if p["name"] == "趋势轨道")
                with self.subTest(offset=offset, value=value):
                    if value is None and offset >= -20:
                        self.assertIsNone(trend["hit"])
                        self.assertNotIn("trend_score", trend)
                    else:
                        self.assertTrue(trend["hit"])
                        self.assertIsInstance(trend["volume_points"], int)
                    run = dict(mode="synthetic", trade_date=DAY, batch_id="audit", as_of=CUT,
                               rows=[row | {"patterns": restored}])
                    pool = next(p for p in project_pools(run) if p["name"] == "趋势轨道")
                    self.assertEqual(bool(pool["members"]), trend["hit"] is True)
        for value in ("bad", "NaN", "Infinity", "-Infinity", D("NaN"), D("Infinity"), True, 1.5):
            row, bars, features = next(market())
            bars[-10]["volume"] = value
            with self.subTest(invalid=repr(value)), self.assertRaises(ValueError):
                analyze_patterns(row, bars, features, as_of=CUT, trade_date=DAY)

    def test_trend_zero_volume_ratio_requires_a_positive_mean(self):
        row, bars, features = next(market())

        def rules():
            return {p["name"]: p for p in analyze_patterns(
                row, bars, features, as_of=CUT, trade_date=DAY)}

        complete = rules()
        bars[-1]["volume"] = 0
        current_zero = rules()["趋势轨道"]
        self.assertTrue(current_zero["hit"])
        # A measured zero divided by a positive mean is zero. The existing
        # rising-MA, ratio < 0.9 predicate awards four points.
        self.assertEqual(current_zero["volume_points"], 4)
        for bar in bars[-20:]:
            bar["volume"] = 0
        all_zero = rules()
        trend = all_zero["趋势轨道"]
        self.assertIsNone(trend["hit"])
        self.assertIn("量比未定义", "、".join(trend["reasons"]))
        self.assertNotIn("volume_points", trend)
        self.assertNotIn("trend_score", trend)
        self.assertEqual(all_zero["稳态上行"], complete["稳态上行"])
        # This mean includes today: nineteen zeroes plus a positive current
        # observation still has a defined ratio and must remain calculable.
        bars[-1]["volume"] = 1
        positive_mean = rules()["趋势轨道"]
        self.assertTrue(positive_mean["hit"])
        self.assertEqual(positive_mean["volume_points"], 6)

    def test_negative_volume_is_rejected_even_with_incomplete_prices(self):
        for offsets in ((-1,), (-10,), tuple(range(-20, 0))):
            for missing in (None, "open", "high", "low", "close"):
                row, bars, features = next(market())
                for offset in offsets:
                    bars[offset]["volume"] = -100_000_000
                    if missing:
                        bars[offset].pop(missing)
                for lots in ((), (bars[offsets[0]]["trade_date"],)):
                    with self.subTest(offsets=offsets, missing=missing, lots=lots):
                        with self.assertRaisesRegex(ValueError, "规则窗口价量不符"):
                            analyze_patterns(row, bars, features, as_of=CUT, trade_date=DAY, lot_dates=lots)
        # Incomplete, nonnegative observations remain an ordinary evidence gap.
        for value in (0, None):
            row, bars, features = next(market())
            bars[-10].update(close=None, volume=value)
            trend = next(p for p in analyze_patterns(row, bars, features, as_of=CUT, trade_date=DAY)
                         if p["name"] == "趋势轨道")
            self.assertIsNone(trend["hit"])

    def test_daily_pipeline_and_exchange_inputs_reject_negative_volume(self):
        from tests.test_market import market_fixture
        from tests.test_workbench import AS_OF, exchange_fixture
        from tianshu.pipeline import analyze
        data, ref, permit = market_fixture()
        data["evidence"][0]["bar"]["payload"]["volume"] = -1
        with self.assertRaises(ValueError):
            analyze(data, ref, AS_OF, permit)
        for source in ("SSE", "SZSE"):
            data, ref, permit = exchange_fixture(source)
            raw = data["observations"][0]["raw_close"]
            if source == "SSE":
                raw["snap"][5] = -1
            else:
                raw["data"]["volume"] = -1
            from datetime import datetime
            with self.subTest(source=source), self.assertRaises(ValueError):
                analyze(data, ref, datetime.fromisoformat(ref["as_of"]), permit)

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
