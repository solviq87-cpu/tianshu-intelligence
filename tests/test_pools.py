"""Synthetic logical checks. No external data, accounts, signals or transmissions."""

from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal as D
import json
from unittest import TestCase

from tianshu.daily_patterns import QuantRanks
from tianshu.pools import analyze_patterns, project_pools

DAY = "2026-12-29"
CUT = DAY + "T16:00:00+08:00"
SOURCE = DAY + "T15:30:00+08:00"
ENTITY = "SH:stock:990111"


def candles(n=90):
    days = []
    d = date.fromisoformat(DAY)
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d -= timedelta(days=1)
    return [dict(trade_date=day, open="10", high="10.1", low="9.9", close="10", volume=10000,
                 turnover="4", prior="10", limit_pct="10", amount="100000")
            for day in reversed(days)]


def analyzed(bars, features=None, status="eligible"):
    last = bars[-1] if bars else candles(1)[0]
    row = dict(entity_id=ENTITY, signal_id="signal-A", source_time=SOURCE, status=status,
               price=last["close"], prior=last["prior"], amount=last["amount"], turnover=last["turnover"],
               reasons=["公告硬风险"] if status == "blocked" else [], sector="测试板块", name="合成样例")
    row["patterns"] = analyze_patterns(row, bars, features or {}, as_of=CUT, trade_date=DAY)
    return row


def get(row, group, name):
    return next(p for p in row["patterns"] if (p["group"], p["name"]) == (group, name))["hit"]


def batch(row):
    return dict(mode="synthetic", trade_date=DAY, batch_id="A", as_of=CUT, rows=[row])


def views(run, session=None):
    return {p["name"]: p for p in project_pools(run, session=session)}


def packet(field, value, unit, observed=SOURCE):
    return dict(schema_version=0, entity_id=ENTITY, source="synthetic-feed",
                quality="available", source_time=SOURCE, received_time=SOURCE,
                payload=dict(entity_id=ENTITY, trade_date=DAY, batch_id="A", field=field,
                             unit=unit, value=value, observed_at=observed, known_at=SOURCE,
                             recorded_at=SOURCE, upstream="synthetic-input", evidence_ref="sample"))


class DailyPools(TestCase):
    def test_raw_public_factors_separate_zero_readings_from_undefined_values(self):
        from tianshu.daily_patterns import _bars
        from tianshu.research_rules import public_observations
        from contracts.observation import parse_timestamp

        def values(entries):
            row = analyzed(entries)
            bars = _bars(entries, row, DAY, parse_timestamp(CUT))
            return {v["key"]: v["value"] for v in public_observations(bars)["values"]}

        entries = candles(21)
        entries[0]["amount"] = None
        flat = values(entries)
        self.assertEqual(flat.pop("amihud_illiq20_rmb"), "0")
        self.assertEqual(set(flat.values()), {None})
        for i, item in enumerate(entries):
            item.update(close="10.1" if i % 2 else "10", volume=2**i)
        # Constant volume relatives differ from a constant level.
        changed = values(entries)
        self.assertIsNone(changed["qlib_cord20"])
        self.assertEqual(changed["qlib_vsumd20"], "1")
        self.assertEqual(changed["qlib_sumd20"], "0")
        for i, item in enumerate(entries):
            item["volume"] = 10_000 + 100*(i % 2)
        alternate = values(entries)
        self.assertEqual(alternate["qlib_vsumd20"], "0")
        self.assertEqual(D(alternate["qlib_cord20"]), 1)
        entries[2]["volume"] = 0
        for incomplete in (entries, entries[1:]):
            normalized = _bars(incomplete, analyzed(incomplete), DAY, parse_timestamp(CUT))
            self.assertIn("reason", public_observations(normalized))

    def test_research_breakout_requires_traded_history_without_hiding_shorter_signals(self):
        bars = candles(21)
        bars[-1].update(close="10.3", high="10.3", volume=16000, amount="164800")
        self.assertTrue(get(analyzed(bars), "研究", "平台突破"))
        for missing in (0, None):
            with self.subTest(missing=missing):
                broken = deepcopy(bars)
                # A no-trade or unverified-volume session inside the preceding
                # 20 sessions cannot prove a traded platform high.
                broken[6]["volume"] = missing
                broken[6]["amount"] = "0" if missing == 0 else None
                row = analyzed(broken)
                self.assertIsNone(get(row, "研究", "平台突破"))
                # The final six sessions are intact; keep their independent evidence.
                self.assertTrue(get(row, "研究", "量价齐升"))
                # The supplemental field is identity- and time-bound, but
                # does not itself establish a traded historical window.
                claimed = analyzed(broken, {"research": [
                    packet("close_over_prior_20_high", D("1.05"), "ratio")]})
                self.assertIsNone(get(claimed, "研究", "平台突破"))
                self.assertTrue(get(claimed, "研究", "量价齐升"))
        # SZSE's verified positive monetary turnover can prove a traded price
        # even where exact shares are unavailable. Never synthesize those shares.
        rounded = deepcopy(bars)
        rounded[6]["volume"] = None
        self.assertTrue(get(analyzed(rounded), "研究", "平台突破"))
        rounded[-2]["volume"] = None
        self.assertIsNone(get(analyzed(rounded), "研究", "量价齐升"))
        self.assertTrue(get(analyzed(bars), "研究", "平台突破"))

    def test_three_playbooks_and_their_similar_36_rules_have_distinct_boundaries(self):
        def replay(prices, size):
            bars = candles(len(prices))
            previous = D(prices[0]) / 100
            for bar, cents in zip(bars, prices):
                price = D(cents) / 100
                bar.update(close=price, prior=previous, open=previous, high=max(price, previous) + D(".10"),
                           low=min(price, previous) - D(".10"))
                previous = price
            bars[-1].update(volume=size, amount=price * size)
            return analyzed(bars)

        row = replay([1000]*20 + [1020], 16000)
        self.assertTrue(get(row, "研究", "平台突破"))
        self.assertIsNone(get(row, "研究战法", "平台放量突破"))
        row = replay([1000]*26 + [1005], 15000)
        self.assertFalse(get(row, "研究", "平台突破"))
        self.assertTrue(get(row, "研究战法", "平台放量突破"))
        row = replay([1000]*22 + [1080]*4 + [1075], 3700)
        self.assertFalse(get(row, "研究", "趋势回踩"))
        self.assertTrue(get(row, "研究战法", "多头趋势缩量回踩"))
        row = replay([1000]*26 + [1005], 10000)
        self.assertTrue(get(row, "研究", "趋势回踩"))
        self.assertFalse(get(row, "研究战法", "多头趋势缩量回踩"))
        row = replay([1000]*19 + [1010, 1000, 1020, 1010, 1030, 1020, 1040, 1030], 10000)
        self.assertFalse(get(row, "研究", "MACD转强"))
        self.assertTrue(get(row, "研究战法", "动量加速"))

    def test_playbook_scores_are_measured_by_close_with_original_ladder_and_thresholds(self):
        def supplied(key, value, at="14:57:50"):
            instant = DAY + "T" + at + "+08:00"
            p = packet(key, value, "score", instant)
            p.update(source_time=instant, received_time=instant)
            p["payload"].update(known_at=instant, recorded_at=instant)
            return p

        for name, level, fields in (
            ("低波动与质量共振", 0, dict(lowVolatilityScore=70, roeQualityScore=65)),
            ("首板质量", 1, dict(sealQualityScore=70)),
            ("一进二承接", 1, dict(auctionQualityScore=65, sectorHeatScore=65)),
            ("二进三强弱", 2, dict(auctionQualityScore=70, promotionScore=70)),
            ("炸板回封", None, dict(resealScore=70, sealQualityScore=70)),
            ("板块龙头共振", None, dict(leaderStrengthScore=75, sectorHeatScore=70)),
            ("资金持续性", None, dict(moneyPersistenceScore=70, fundFlowScore=65)),
        ):
            bars = candles(27) if level is not None else []
            for age, bar in enumerate(reversed(bars)):
                bar.update(upper_limit=11)
                if age < level:
                    bar.update(close=11, high=11)
                if age + 1 < level:
                    bar.update(prior=11, open=11, low=D("10.9"), upper_limit=D("12.1"),
                               close=D("12.1"), high=D("12.1"))
            proofs = [supplied(k, v) for k, v in fields.items()]
            def hit(ps, history=bars):
                return get(analyzed(history, {"research": ps}), "研究战法", name)
            with self.subTest(name=name):
                self.assertTrue(hit(proofs))
                blocked = analyzed(bars, {"research": proofs}, status="blocked")
                fact = next(p for p in blocked["patterns"] if p["group"] == "研究战法" and p["name"] == name)
                self.assertIsNone(fact["hit"])
                self.assertTrue(fact["risk_blocked"] and fact["observed_hit"])
                if level is not None:
                    self.assertIsNone(hit(proofs, bars[1:]))
                if level:
                    self.assertIsNone(hit(proofs, bars[:-1] + [bars[-1] | dict(upper_limit=None)]))
                    self.assertFalse(hit(proofs, bars[:-1] + [bars[-1] | dict(upper_limit=13)]))
                for i, (key, value) in enumerate(fields.items()):
                    missing = proofs[:i] + proofs[i+1:]
                    self.assertIsNone(hit(missing))
                    self.assertFalse(hit(missing + [supplied(key, D(value) - D(".01"))]))
                    self.assertIsNone(hit(missing + [supplied(key, value, "15:00:00.001")]))
                    with self.assertRaisesRegex(ValueError, "范围"):
                        hit(missing + [supplied(key, 101)])

    def test_single_daily_projection_reports_eligibility_separately(self):
        bars = candles()
        bars[0]["turnover"] = None  # No complete window for modeled inventory.
        bars[-1].update(high="10.5", close="10.4", turnover="6", volume=20000)
        row = analyzed(bars, {"float_cap_cny": 5_000_000_000}, status="blocked")
        run = batch(row)
        before = deepcopy(run)
        pools = views(run)
        self.assertEqual(run, before)
        self.assertEqual(len(pools), 22)
        self.assertEqual(pools["系统精选"]["state"], "not_run")
        combined = pools["全部命中"]
        self.assertEqual(combined["state"], "partial")
        self.assertEqual(len(combined["members"]), 1)
        self.assertEqual(combined["members"], pools["量化发现"]["members"])
        member = combined["members"][0]
        self.assertEqual(member["signal_id"], row["signal_id"])
        self.assertEqual(member["status"], "blocked")
        self.assertFalse(member["active"])
        self.assertFalse(member["formal"])
        self.assertIn("公告硬风险", member["reasons"])
        self.assertTrue(get(row, "量化", "换手加速"))
        self.assertTrue(get(row, "量化", "放量突破二十日高"))
        self.assertIsNone(get(row, "量化", "三连阳换手前百"))
        self.assertTrue(get(row, "形态", "倍量过左峰"))
        self.assertTrue(get(row, "形态", "均线粘合突破"))
        self.assertTrue(get(row, "形态", "箱体收盘突破"))
        self.assertFalse(get(row, "形态", "强势趋势形态"))
        self.assertEqual(sum(r["group"] != "研究战法" for r in row["patterns"]), 65)
        self.assertEqual(sum(r["group"] == "研究" for r in row["patterns"]), 36)
        self.assertEqual(sum(r["group"] == "研究战法" for r in row["patterns"]), 10)
        json.dumps(pools, allow_nan=False)
        json.dumps(run, allow_nan=False)

    def test_each_shape_uses_only_its_required_uninterrupted_window(self):
        sizes = {"N字反转": 7, "箱体收盘突破": 16, "老鸭头再金叉": 80,
                 "均线粘合突破": 60, "倍量过左峰": 61, "强势趋势形态": 60}
        for patch in (dict(action="dividend"), dict(volume=0), dict(prior=None)):
            for age in (0, 7, 15, 16, 59, 60, 61, 79, 80):
                if age == 0 and "prior" in patch:
                    continue  # The current reference close is mandatory at import.
                with self.subTest(patch=patch, age=age):
                    bars = candles(81)
                    bars[-1].update(close="10.60", high="10.70", volume=20000)
                    bars[-1-age].update(patch)
                    row = analyzed(bars)
                    for name, length in sizes.items():
                        self.assertEqual(get(row, "形态", name) is None, age < length, name)

    def test_modeled_inventory_is_not_a_turnover_rank(self):
        # Uniform days: 7.25 of 15.5 triangular weight below the middle cent.
        model = next(p for p in analyzed(candles())["patterns"] if p["name"] == "筹码密集突破")
        self.assertIn("46.7741935%", model["reasons"][0])
        bars = candles(91)
        for b in bars:
            b.update(open="10", high="10", low="10", close="10", turnover=100)
        bars[0]["turnover"] = None
        bars[-1].update(open="11", high="11", low="11", close="11", turnover=20)
        self.assertTrue(get(analyzed(bars), "十四条件", "筹码密集突破"))
        bars[-1]["turnover"] = 19
        row = analyzed(bars, {"float_cap_cny": 5_000_000_000})
        chip = next(p for p in row["patterns"] if p["name"] == "筹码密集突破")
        self.assertFalse(chip["hit"])
        self.assertIn("模型估计获利盘 81%", chip["reasons"][0])
        self.assertFalse(get(row, "量化", "三连阳换手前百"))
        for i, price in ((-10, "11"), (-8, "11"), (-3, "10.1"), (-2, "10.2"), (-1, "10.4")):
            bars[i].update(open=price, high=price, low=price, close=price)
        row = analyzed(bars, {"float_cap_cny": 5_000_000_000})
        self.assertIsNone(get(row, "量化", "三连阳换手前百"))
        bars[1]["turnover"] = None
        chip = next(p for p in analyzed(bars)["patterns"] if p["name"] == "筹码密集突破")
        self.assertIn("缺获利盘", chip["reasons"][0])

    def test_six_known_matches_cannot_replace_the_float_cap_prescreen(self):
        ticks = [dict(time="09:21", price=10, volume=100), dict(time="09:23", price="10.03", volume=60),
                 dict(time="09:24", price="10.03", volume=60)]
        facts = dict(total_cap_cny=6_000_000_000, streak=0, sector_pct=2, whale=True,
                     whale_net_cny=100000, auction_minutes=ticks)
        for cap, state, counts in ((None, "missing", []), (3_999_999_999, "ready", []),
                                   (4_000_000_000, "ready", [6]), (5_000_000_000, "ready", [7])):
            with self.subTest(cap=cap):
                row = analyzed([], facts if cap is None else dict(facts, float_cap_cny=cap), status="observe")
                pool = views(batch(row))["十四条件"]
                self.assertEqual((pool["state"], [m["hits"] for m in pool["members"]]), (state, counts))
                self.assertGreaterEqual(sum(p["hit"] is True for p in row["patterns"]
                                            if p["group"] == "十四条件"), 6)

    def test_absent_risk_inputs_and_exclusion_have_distinct_outcomes(self):
        bars = candles(61)
        bars[-1].update(close="10.5", high="10.5", volume="18000")
        f = dict(float_cap_cny=5_000_000_000, sector_limit_count=2, auction_price="10.4",
                 auction_amount_cny=50_000_000, whale=True, whale_net_cny=99)
        missing = views(batch(analyzed(bars, f)))["十四条件"]
        self.assertEqual(missing["state"], "missing")
        success = views(batch(analyzed(bars, f | {"streak": 0})))["十四条件"]
        self.assertEqual(len(success["members"]), 1)
        veto = views(batch(analyzed(bars, f | {"streak": 4})))["十四条件"]
        self.assertEqual(veto["state"], "ready")
        self.assertEqual(veto["members"], [])
        self.assertTrue(get(analyzed(bars), "形态", "倍量过左峰"))
        bars[-1]["volume"] = "17999"
        self.assertFalse(get(analyzed(bars), "形态", "倍量过左峰"))
        self.assertIsNone(get(analyzed(bars[1:]), "形态", "倍量过左峰"))

    def test_two_day_rank_uses_the_whole_roster_before_cap_filter_and_quarantines_boundary_ties(self):
        bars = candles()
        for i, price in ((-10, "11"), (-8, "11"), (-3, "10.1"), (-2, "10.2"), (-1, "10.4")):
            bars[i].update(open=price, high=price, low=price, close=price)
            if i != -1:
                bars[i+1]["prior"] = price
        small = candles(5)
        small[-2]["turnover"] = "6"
        for yesterday, size, n, expected in ((8, 101, 5, True), (4, 101, 5, False), (6, 101, 5, None),
                                            (8, 102, 5, None), (8, 101, 4, None)):
            with self.subTest(yesterday=yesterday, size=size, days=n):
                ranks = QuantRanks()
                bars[-2]["turnover"] = yesterday
                target = analyzed(bars)
                target["patterns"] = analyze_patterns(target, bars, dict(float_cap_cny=5_000_000_000,
                    profit_pct=80), as_of=CUT, trade_date=DAY, ranks=ranks)
                run = batch(target)
                run["breadth"] = dict(qualified_observed=101, universe_size=size)
                other = analyzed(small)
                for i in range(100):
                    row = other | dict(entity_id=f"SH:stock:998{i:03d}", signal_id=f"small-{i}")
                    row["patterns"] = analyze_patterns(row, small[-n:], dict(float_cap_cny=3_000_000_000),
                                                       as_of=CUT, trade_date=DAY, ranks=ranks)
                    run["rows"].append(row)
                ranks.finish(run, None)
                self.assertIs(get(target, "量化", "三连阳换手前百"), expected)

    def test_quant_negative_is_not_missing_only_when_all_known(self):
        f = {"float_cap_cny": 3_999_999_999}
        empty = views(batch(analyzed([], f)))["量化发现"]
        self.assertEqual((empty["state"], empty["members"]), ("ready", []))
        unknown = views(batch(analyzed([])))["量化发现"]
        self.assertEqual((unknown["state"], unknown["members"]), ("missing", []))
        self.assertIsNone(get(analyzed([], {"total_cap_cny": 6_000_000_000}), "十四条件", "流通市值"))

    def test_n_shape_and_auction_without_volume_imputation(self):
        bars = candles(7)
        for b, close in zip(bars, ["10", "10.3", "10.6", "10.4", "10.3", "10.4", "10.8"]):
            b.update(open=close, high=close, low=close, close=close)
        bars[-1].update(open="10.5", low="10.5", volume=12000)
        ticks = [dict(time="09:21", price=10, volume=100), dict(time="09:23", price="10.03", volume=60),
                 dict(time="09:24", price="10.03", volume=60)]
        row = analyzed(bars, dict(auction_minutes=ticks))
        self.assertTrue(get(row, "形态", "N字反转"))
        self.assertTrue(get(row, "十四条件", "竞价红绿柱"))
        self.assertTrue(get(row, "十四条件", "竞价尾段抢筹"))
        ticks[-1].pop("volume")
        row = analyzed(bars, dict(auction_minutes=ticks))
        self.assertIsNone(get(row, "十四条件", "竞价尾段抢筹"))
        self.assertTrue(get(row, "十四条件", "竞价红绿柱"))
        with self.assertRaises(ValueError):
            analyzed(bars, dict(auction_minutes=ticks[::-1]))

    def test_trend_controls_and_real_streak_are_separate(self):
        bars = candles(61)
        for i, b in enumerate(bars[-8:]):
            close = D(10) + D(".1") * (i+1)
            b.update(open=str(close), high=str(close), low=str(close), close=str(close), prior=str(close-D(".1")))
        f = dict(float_cap_cny=5_000_000_000, main_inflow_cny=1)
        row = analyzed(bars, f)
        for name in ("稳态上行", "小阳线", "趋势轨道"):
            self.assertTrue(get(row, "趋势", name))
        self.assertIsNone(get(row, "十四条件", "排除四连板及以上"))
        self.assertFalse(get(analyzed(bars, f | {"main_inflow_3d_cny": -1}), "趋势", "趋势轨道"))
        bars[-25]["limit_pct"] = None
        self.assertIsNone(get(analyzed(bars, f), "形态", "强势趋势形态"))
        self.assertTrue(get(analyzed(bars, f), "趋势", "稳态上行"))

    def test_missing_scan_scope_cannot_restore_the_whole_roster(self):
        from tests.test_scan_raw import listed, project, sample
        run, market, histories = sample()
        raw = market["system_picks"]["payload"]["raw_scan"]
        catchup = market["catchup"] = deepcopy(market["system_picks"])
        del catchup["payload"]["raw_scan"]
        catchup["payload"]["sectors"] = listed([])
        run["rows"][0]["status"] = "observe"
        for row, quote in zip(run["rows"], raw["universe"]["items"]):
            features = dict(float_cap_cny=quote["float_cap_cny"], main_inflow_cny=quote["main_inflow_cny"],
                            main_inflow_3d_cny=sum(f["main_net_cny"] for f in quote["funds"]),
                            streak=0, sector_limit_count=0, sector_pct=2, auction_price=row["prior"],
                            auction_amount_cny=500_000, whale=True, whale_net_cny=200_000_000)
            row["patterns"] = analyze_patterns(row, histories[row["entity_id"]], features,
                                               as_of=run["as_of"], trade_date=run["trade_date"])
        standalone = views(run)
        self.assertTrue(standalone["十四条件"]["members"])
        # No flow_gate at all is also missing evidence. A technical match
        # cannot be promoted to a member of the four-way union.
        gated = project(run, market, histories)
        self.assertEqual((gated["十四条件"]["state"], gated["十四条件"]["members"]), ("missing", []))
        self.assertEqual(gated["系统精选"]["state"], "ready")
        first = gated["系统精选"]["members"][0]
        self.assertEqual((first["status"], first["active"], first["formal"]), ("observe", False, False))
        raw["universe"]["count"] += 1
        incomplete = project(run, market, histories)
        self.assertEqual(incomplete["稳态上行"], standalone["稳态上行"])
        for name in ("趋势轨道", "小阳线"):
            self.assertTrue(gated[name]["members"])
            self.assertEqual((incomplete[name]["state"], incomplete[name]["members"]), ("missing", []))
        raw["universe"]["count"] -= 1
        for quote in raw["universe"]["items"]:
            quote["listed_on"] = DAY
        excluded = project(run, market, histories)
        for name in ("趋势轨道", "小阳线"):
            self.assertEqual((excluded[name]["state"], excluded[name]["members"]), ("ready", []))

    def test_session_hits_expire_at_the_batch_cutoff_without_formal_authority(self):
        row = analyzed(candles())
        events = [dict(source_time=SOURCE, kind=k, active=True, reason="合成记录", valid_until=CUT)
                  for k in ("move", "focus_in")]
        obs = dict(entity_id=ENTITY, events=events, focus=True, name=row["name"], sector=row["sector"],
                   prior=row["prior"], price=row["price"], kind="close", status="观察", valid_until=CUT,
                   relay=dict(confirmed_close=True, streak=1, breaks=0))
        session = batch(obs) | {"as_of": SOURCE}
        at_end = views(batch(row), session)
        for name in ("涨停图谱", "异动轨迹", "重点跟踪"):
            hit, = at_end[name]["members"]
            self.assertFalse(hit["formal"])
            self.assertFalse(hit["active"])
        for name in ("异动轨迹", "重点跟踪"):
            self.assertIn("已失效", at_end[name]["members"][0]["reasons"][0])
        for status in ("eligible", "observe", "blocked"):
            before = views(batch(row | {"status": status}) | {"as_of": SOURCE}, session)
            for name in ("异动轨迹", "重点跟踪"):
                hit, = before[name]["members"]
                self.assertIs(hit["active"], status == "eligible")
                self.assertFalse(hit["formal"])
        obs["valid_until"] = DAY + "T15:45:00+08:00"
        stale = views(batch(row) | {"as_of": obs["valid_until"]}, session)
        for name in ("异动轨迹", "重点跟踪"):
            self.assertFalse(stale[name]["members"][0]["active"])
        self.assertTrue(all(e["active"] for e in events))

    def test_research_windows_neither_wait_for_macd_nor_bridge_incomplete_bars(self):
        bars = candles(27)
        bars[-1].update(close="10.4", high="10.5")
        for n in (9, 10, 14, 15, 19, 20, 26, 27):
            with self.subTest(days=n):
                row = analyzed(bars[-n:])
                self.assertIs(get(row, "研究", "均线多头"), True if n >= 20 else None)
                self.assertIs(get(row, "研究", "MACD转强"), True if n == 27 else None)
                results = {r["name"]: r["reasons"] for r in row["patterns"] if r["group"] == "研究"}
                self.assertEqual("缺少证据" in results["均线多头"][0], n < 10)
                self.assertEqual("缺少证据" in results["超跌修复"][1], n < 15)
                self.assertFalse(views(batch(row))["全部命中"]["members"])
        for missing in (None, 0):
            with self.subTest(volume=missing):
                bars[-20]["volume"] = missing
                row = analyzed(bars)
                self.assertIsNone(get(row, "研究", "均线多头"))
                self.assertIsNone(get(row, "研究", "MACD转强"))
                bars[-20]["volume"] = 10000
                bars[-21]["volume"] = missing
                row = analyzed(bars)
                self.assertTrue(get(row, "研究", "均线多头"))
                self.assertIsNone(get(row, "研究", "MACD转强"))
                bars[-21]["volume"] = 10000

    def test_research_age_is_per_rule_and_not_a_signal(self):
        r = [packet("leader_rank", 1, "rank"),
             packet("daily_return_pct", D(2), "percent"), packet("volume_ratio", D("1.5"), "ratio"),
             packet("close_location", 1, "ratio"), packet("minutes_to_close", 8, "minutes")]
        row = analyzed([], {"research": r})
        self.assertTrue(get(row, "研究", "量价齐升"))
        self.assertIsNone(get(row, "研究", "尾盘确认"))
        self.assertEqual(views(batch(row))["全部命中"]["members"], [])
        for change in ({"field": "not_a_field"}, {"unit": "CNY"}, {"value": True},
                       {"value": 0}, {"entity_id": "SH:stock:990222"},
                       {"recorded_at": DAY + "T16:01:00+08:00"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                analyzed([], dict(research=[r[0] | {"payload": r[0]["payload"] | change}]))
        with self.assertRaises(ValueError):
            analyzed([], dict(research=r + [r[0]]))
        with self.assertRaises(ValueError):
            analyzed(candles(27), dict(research=r))

    def test_future_mixed_duplicate_window_rejected_and_session_linked(self):
        bars = candles(7)
        with self.assertRaises(ValueError):
            analyzed(bars[::-1])
        with self.assertRaises(ValueError):
            analyzed(bars + [bars[-1]])
        with self.assertRaises(ValueError):
            analyzed(bars + [bars[-1] | dict(trade_date="2026-12-30")])
        with self.assertRaises(ValueError):
            analyzed(bars[:-1] + [bars[-1] | dict(entity_id="SZ:stock:999999")])
        row = analyzed(bars)
        event = dict(source_time=SOURCE, kind="move", active=False, reason="历史异动")
        obs = dict(entity_id=ENTITY, events=[event], focus=False, name=row["name"], sector=row["sector"],
                   prior=row["prior"], price=row["price"], kind="close", relay={"touched": True})
        session = batch(obs)
        v = views(batch(row), session)
        self.assertEqual(v["涨停图谱"]["state"], "missing")
        self.assertIn("已失效", v["异动轨迹"]["members"][0]["reasons"][0])
        with self.assertRaises(ValueError):
            views(batch(row), session | dict(batch_id="other"))
