"""Isolated inputs only. Assert frozen behavior, never trading performance."""
from fractions import Fraction as F
import json
from math import log1p
from statistics import correlation
from unittest import TestCase
from unittest.mock import patch

from tests import test_workbench as workbench
from tests.test_pool_input import record, stock_packet, NOW, DAY
from tests.test_study import study_fixture
from tianshu.archive import list_runs, save
from tianshu.operations import verify_archive
from tianshu.pipeline import analyze
from tianshu.pool_archive import public_pools, _previous
from tianshu.review import public_reviews
from tianshu.shortline_research import _daily, _preferences, _morning, _context
from tianshu.study import public_studies, save_study


def values(facts):
    return {f["key"]: f["result"] for f in facts}


def candle(price, volume=100):
    return dict(close=F(price), high=F(price), low=F(price), open=F(price), volume=F(volume))


def morning():
    tape = []
    for i in range(1, 31):
        v = 10 if i <= 15 else 20
        price = 9 if i == 1 else 11 if i == 30 else 10
        tape.append(dict(end=DAY+"T"+("10:00" if i == 30 else f"09:{30+i}")+":00+08:00",
                         open=price, high=11, low=9, close=price, amount=10*v, volume=v))
    return tape


class Research(TestCase):
    setUp = workbench.WorkbenchTests.setUp
    cli = workbench.WorkbenchTests.cli
    ingest = workbench.WorkbenchTests.ingest
    request = workbench.WorkbenchTests.request
    serve = workbench.WorkbenchTests.serve

    def test_boundaries(self):
        bars = [candle(100) for _ in range(45)]
        flat = values(_daily(bars))
        for key in ("rsv", "linear", "corr"):
            self.assertIsNone(flat[key])
        bars[-1] = candle(102, 140)
        hit = values(_daily(bars))
        for key in ("break10", "break20", "aroon", "macd30"):
            self.assertTrue(hit[key])
        bars[-1]["volume"] = F(139)
        self.assertFalse(values(_daily(bars))["break20"])
        self.assertNotIn("linear", values(_daily(bars[-44:])))
        self.assertNotIn("macd30", values(_daily(bars[-39:])))
        self.assertNotIn("break20", values(_daily(bars[-30:])))
        bars = [candle(300+i, 100+i*i) for i in range(45)]
        out = values(_daily(bars))
        self.assertTrue(out["signed"] and out["linear"])
        expected = correlation([1/(299+i) for i in range(25, 45)], [log1p(100+i*i) for i in range(25, 45)])
        self.assertAlmostEqual(float(out["corr"]), expected, places=6)
        bars = [candle(102) | dict(high=F(110), low=F(100)) for _ in range(44)]
        bars[-2]["close"] = F(103)
        bars.append(candle("104.5", 110))
        self.assertTrue(values(_daily(bars))["rsv"])
        bars[-1] = candle(111, 130)
        self.assertTrue(all(values(_daily(bars))[k] for k in ("28:1", "28:2", "28:3")))

    def test_fixed_windows_and_recursive_seed_sensitivity(self):
        # Same evaluation date throughout. Only the amount of earlier history changes.
        history = [candle(80 if i < 10 else 100+i%3, 100+i*i) for i in range(55)]
        def facts(n):
            return {f["key"]: f for f in _daily(history[-n:])}

        full = facts(55)
        for n, keys in ((21, ("28:1", "28:2", "28:3")), (31, ("break10", "break20")),
                        (40, ("aroon", "compress", "pullback", "reclaim")),
                        (45, ("linear", "signed", "corr", "rsv"))):
            before, ready = facts(n-1), facts(n)
            for key in keys:
                self.assertNotIn(key, before)
                self.assertEqual(ready[key], full[key])
        # Recursive evidence retains its own start. Compare the actual displayed
        # recurrence, not a universal convergence tolerance or a trading cutoff.
        for n, key in ((31, "band"), (31, "recovery"), (40, "macd30")):
            self.assertNotIn(key, facts(n-1))
            self.assertNotEqual(facts(n)[key]["note"], full[key]["note"])
        for n in (40, 55):
            prices = [bar["close"] for bar in history[-n:]]
            fast = slow = prices[0]
            signal = F(0)
            for price in prices[1:]:
                fast += 2*(price-fast)/13
                slow += 2*(price-slow)/27
                signal += (fast-slow-signal)/5
            self.assertIn(f"→ {float(fast-slow-signal):.6g}，", facts(n)["macd30"]["note"])

    def test_personal_is_separate(self):
        row = dict(entity_id="SH:stock:600001")
        bars = [candle(100)] + [candle(p) | dict(open=F(p-1)) for p in (105, 106, 108, 110)]
        def read(n):
            return values(_preferences(row, dict(total_cap_cny=n*10**8), bars))
        self.assertTrue(read(50)["candles"])
        bars[-1]["close"] = F(111)
        self.assertFalse(read(50)["candles"])
        self.assertEqual(read(50)["size"], read(150)["size"])
        self.assertIn("待核", read(30)["size"])
        self.assertEqual(read(29)["size"], read(151)["size"])
        self.assertEqual(read(49)["size"], read(30)["size"])
        bars.pop(0)
        self.assertIsNone(read(100)["candles"])
        row["entity_id"] = "SH:stock:688001"
        self.assertEqual(read(100), {})

    def test_evidence_scope(self):
        row = dict(price=102, prior=100)
        bars = [dict(amount=9_999_999, turnover=F(".49"), volume=100-i) for i in range(10)]
        features = dict(sector_pct=2, closing_board=dict(streak=3))
        actual = values(_context(row, features, (1, 10), bars))
        self.assertEqual(actual, dict.fromkeys(("75:0", "68:0+1", "57:3", "40:0", "20:2"), True))
        bars[0]["turnover"] = F(".5")
        self.assertFalse(values(_context(row, {}, None, bars))["57:3"])
        bars[0]["amount"] = None
        self.assertEqual(values(_context(row, {}, (1, 9), bars)), {})
        tape = morning()
        self.assertTrue(values(_morning(tape))["LX-01"])
        tape[0]["open"] = 11
        self.assertTrue(values(_morning(tape))["JP-03"])
        tape[20]["amount"] = 1
        self.assertIsNone(values(_morning(tape))["LX-01"])
        del tape[20]
        self.assertIsNone(values(_morning(tape))["LX-02"])
        del tape[5]
        self.assertIsNone(values(_morning(tape))["JP-03"])

    def test_workbench_restart_isolation_and_rollback(self):
        data, ref, grant = record()
        stock, = data["evidence"]
        tape = morning()
        stock["minutes"] = stock_packet(stock, currency="CNY", volume_unit="share",
            price_basis="unadjusted", trade_status="traded", bars=list(reversed(tape)))
        with self.assertRaises(ValueError):
            analyze(data, ref, NOW, grant)
        stock["minutes"]["payload"]["bars"] = tape
        run = analyze(data, ref, NOW, grant)
        row, = run["rows"]
        args = NOW, False, row["signal_id"], row["snapshot_id"]
        with patch("tianshu.pool_archive.short_observations", side_effect=ValueError("interrupted")):
            with self.assertRaisesRegex(ValueError, "interrupted"):
                save(self.db, run, NOW)
        self.assertIsNone(public_pools(self.db, *args))
        save(self.db, run, NOW)
        save(self.db, run, NOW)
        self.assertEqual(verify_archive(self.db)["runs"], 1)
        with self.serve(self.db) as port:
            path = "/api/pools?signal="+args[2]+"&snapshot="+args[3]
            text = self.request(port, path)
            self.assertNotIn("private-input", text)
            actual = json.loads(text)
            self.assertEqual(actual, public_pools(self.db, *args))
            self.assertIsNone(json.loads(self.request(port, path+"x")))
        extra = actual["rows"][0].pop("short_research")
        self.assertTrue(values(extra["facts"])["LX-02"])
        self.assertNotIn("LX-03", values(extra["facts"]))
        self.assertEqual(len(actual["pools"]), 22)
        base = self.directory/"control.sqlite"
        with patch("tianshu.pool_archive.short_observations", return_value=None):
            save(base, run, NOW)
        self.assertEqual(actual, public_pools(base, *args))
        self.assertEqual(public_reviews(base, NOW, False), public_reviews(self.db, NOW, False))
        _, spec, rights = study_fixture()
        spec.update(start_date=DAY, end_date=DAY, horizons=[1], conditions=[])
        spec["calendar"].update(known_at=ref["as_of"], days={DAY: True})
        rights.update(start_date=DAY, through_date=DAY, valid_until=grant["valid_until"])
        def evaluation(db):
            key, _, _ = save_study(db, spec, rights, NOW)
            return public_studies(db, NOW, False, key)["evaluation"]
        self.assertEqual(evaluation(base), evaluation(self.db))

    def test_full_daily_chain(self):
        days = [DAY]
        while len(days) < 45:
            days.append(_previous(days[-1]))
        for day in reversed(days):
            data, ref, grant = record(day)
            stock, = data["evidence"]
            stock["adjustment"] = stock_packet(stock, method="cumulative_ratio", factor=1,
                base_date=days[-1], previous_trade_date=_previous(day), covered_through=day,
                reference_close_cny=10, action="none")
            run = analyze(data, ref, NOW, grant, db=self.db)
            save(self.db, run, NOW)
            if day == days[1]:
                origin = run
                frozen = list_runs(self.db, NOW)[0]
                prior, = origin["rows"]
                query = NOW, False, prior["signal_id"], prior["snapshot_id"]
                prefix = public_pools(self.db, *query)
                self.assertNotIn("linear", values(prefix["rows"][0]["short_research"]["facts"]))
        from tests.test_events import event_fixture, revision
        from tianshu.events import ingest_events
        packet, permit = event_fixture(origin)
        notice, = packet["events"]
        update = revision(notice, "updated", "correct", "catalyst", "合成后续更正")
        for event in (None, notice, update):
            if event:
                self.assertEqual(ingest_events(self.db, dict(packet, events=[event]), permit, NOW), 1)
            # Later receipts may change current holds, never the original verdict,
            # its universe, strategy reasons, frozen risks or research observations.
            self.assertEqual(list_runs(self.db, NOW)[1], frozen)
            self.assertEqual(public_pools(self.db, *query), prefix)
        row, = run["rows"]
        view = public_pools(self.db, NOW, False, row["signal_id"], row["snapshot_id"])
        detail, = view["rows"]
        self.assertEqual(len(detail["research_values"]["values"]), 5)
        study = detail["short_research"]
        self.assertEqual(study["days"], 45)
        self.assertFalse(values(study["facts"])["signed"])
        self.assertIsNone(values(study["facts"])["linear"])

    def test_frozen_cohorts_include_failures(self):
        from tests.test_rotation import linkage_fixture
        from tianshu.rotation import rotation

        today, yesterday = linkage_fixture(True)
        _, first = linkage_fixture()
        def notes():
            return " ".join(rotation(today, [yesterday, first])["cohort_research"])
        self.assertIn("昨日最高 3 板队列共 1 只，今日等权涨跌 -4.13%", notes())
        self.assertIn("同题材其余 3 只", notes())
        self.assertNotIn("溢价修复", notes())
        first["rotation_evidence"]["previous_streaks"][first["rows"][1]["entity_id"]] = 1
        yesterday["rotation_evidence"]["previous_streaks"][yesterday["rows"][1]["entity_id"]] = 2
        today["rotation_evidence"]["previous_streaks"][today["rows"][1]["entity_id"]] = 3
        self.assertNotIn("唯一最高板", notes())
        self.assertIn("队列共 2 只", notes())
        del yesterday["rows"][0]["bar"]["upper_limit"]
        self.assertNotIn("昨日最高", notes())
        self.assertNotIn("唯一最高板", notes())

    def test_prior_setup_is_not_a_trade_or_retroactive_breakout(self):
        bars = [candle(100+i % 2) | dict(high=F(102), low=F(99)) for i in range(44)]
        bars[-1]["close"] = F(99)
        bars.append(candle(110, 140) | dict(low=F(104)))
        result = values(_daily(bars))
        self.assertTrue(result["recovery"] and result["band"] and result["reclaim"])
        self.assertFalse(result["compress"])
        for bar in bars[-6:-1]:
            bar.update(high=F(101), volume=F(80))
        self.assertTrue(values(_daily(bars))["compress"])
        bars[-1]["volume"] = F(20)
        self.assertFalse(values(_daily(bars))["reclaim"])
        self.assertTrue(values(_daily(bars))["compress"])

    def test_block_and_same_source_cash(self):
        for blocked in (False, True):
            data, ref, grant = record()
            stock, = data["evidence"]
            stock["bar"]["source"] = stock["source"]
            stock["bar"]["payload"]["upstream"] = ref["quote_origin"]["upstream"]
            if blocked:
                stock["factors"]["riskScore"] = 90
            db = self.directory/f"{blocked}.sqlite"
            run = analyze(data, ref, NOW, grant)
            save(db, run, NOW)
            row, = run["rows"]
            view = public_pools(db, NOW, False, row["signal_id"], row["snapshot_id"])
            research = view["rows"][0]["short_research"]
            if blocked:
                self.assertEqual(row["status"], "blocked")
                self.assertTrue(research["paused"])
                self.assertFalse(research["facts"])
            else:
                self.assertEqual(F(values(research["facts"])["LX-03"][:-1]), F("0.2"))

    def test_recovery_uses_unrounded_premiums(self):
        from tianshu.rotation import _cohorts
        day = dict(timed=True, sealed_ids=set(), streaks={}, premium=F("-0.01001"))
        prior = dict(premium=F("-0.01002"), sealed_ids={"x"}, streaks={})
        self.assertIn("溢价修复", _cohorts(day, prior)[0])
        self.assertFalse(_cohorts(day, prior | dict(premium=None)))
        self.assertFalse(_cohorts(day, prior | dict(premium=F("-0.009"))))

    def test_match_and_fifteen_minute_confirmation_at_api(self):
        data, ref, grant = record()
        stock, = data["evidence"]
        stock["bar"]["payload"]["open"] = 9
        stock["pattern_inputs"] = stock_packet(stock, sector=stock["sector"], values=dict(auction_price=9))
        tape = morning()
        tape[14]["close"] = 11
        stock["minutes"] = stock_packet(stock, currency="CNY", volume_unit="share",
            price_basis="unadjusted", trade_status="traded", bars=tape)
        for i in [*range(28), 30]:
            end = "15:00" if i == 30 else f"14:{30+i}"
            tape.append(dict(end=DAY+"T"+end+":00+08:00", open=10, high=10, low=9, close=10, amount=100, volume=10))
        self.ingest(data, ref, grant)
        with self.serve(self.db) as port:
            batch, = json.loads(self.request(port))
            row, = batch["rows"]
            path = "/api/pools?signal="+row["signal_id"]+"&snapshot="+row["snapshot_id"]
            pool = json.loads(self.request(port, path))
            facts = values(pool["rows"][0]["short_research"]["facts"])
            self.assertTrue(facts["36:3+29:2"])
            self.assertFalse(facts["36:0"])
            self.assertFalse(facts["9:2+3:2"])
            self.assertFalse(facts["66:0+1"])
            self.assertEqual(len(pool["pools"]), 22)

    def test_full_sector_matched_openings_only(self):
        from tianshu.shortline_research import auction_evidence, _opening
        rows, proof = [], {}
        for i in range(5):
            price = 103 if i < 3 else 100
            rows.append(dict(entity_id=i, sector="甲", bar=dict(open=price), prior=100))
            proof[i] = dict(pattern_inputs=dict(source="合成", payload=dict(
                upstream="甲源", values=dict(auction_price=price))))
        industries = {"甲": ((0, 5), None)}
        def result():
            return values(_opening(rows[0], *auction_evidence(rows, proof, {}, industries)))
        self.assertTrue(result()["36:4"])
        self.assertTrue(result()["36:0"])
        self.assertIsNone(result()["36:3+29:2"])
        proof[4]["pattern_inputs"]["payload"]["upstream"] = "乙源"
        self.assertNotIn("36:4", result())
        del proof[0]["pattern_inputs"]
        self.assertEqual(result(), {})

    def test_tail_requires_closed_minute_chain(self):
        from tianshu.shortline_research import _closing
        tape = [dict(end=DAY+f"T14:{i}:00+08:00", close=99) for i in range(30, 60)]
        tape.append(dict(end=DAY+"T15:00:00+08:00", close=103))
        row = dict(price=103, turnover="0.5", bar=dict(high=110, low=90), minutes=dict(bars=tape))
        actual = values(_closing(row))
        self.assertTrue(actual["9:2+3:2"])
        self.assertFalse(actual["66:0+1"])
        del tape[-3:-1]
        self.assertTrue(values(_closing(row))["9:2+3:2"])
        del tape[10]
        self.assertIsNone(values(_closing(row))["9:2+3:2"])

    def test_three_dated_funds_never_replace_a_score(self):
        days = [_previous(_previous(DAY)), _previous(DAY), DAY]
        for name, sequence in (("negative", [-7, 0, 5]), ("positive", [-3, 0, 5]),
                               ("missing", [None, 0, 5]), ("switched", [-3, 0, 5])):
            db = self.directory/(name+".sqlite")
            for day, amount in zip(days, sequence):
                data, ref, grant = record(day)
                stock, = data["evidence"]
                del stock["factors"]["fundFlowScore"]
                if amount is not None:
                    packet = stock_packet(stock, sector=stock["sector"], values=dict(main_inflow_cny=amount))
                    if day == days[0] and name == "switched":
                        packet["payload"]["upstream"] = "unit-primary"
                    stock["pattern_inputs"] = packet
                run = analyze(data, ref, NOW, grant, db=db)
                save(db, run, NOW)
            row, = run["rows"]
            result = public_pools(db, NOW, False, row["signal_id"], row["snapshot_id"])
            facts = values(result["rows"][0]["short_research"]["facts"])
            self.assertIs(facts.get("ZJ-04"), {"positive": True, "negative": False}.get(name))
            self.assertEqual(row["status"], "observe")
            self.assertIn("资金强度缺证", str(row["partial_rules"]))

    def test_missing_independent_scores_remain_unknown(self):
        fields = ("trendScore relativeStrengthScore maAlignmentScore positionScore fundFlowScore "
                  "riskScore oversoldScore reversalScore").split()
        for scope, names in (("stock", fields), ("market", (
                "indexTrendScore", "marketVolumeScore", "riskScore", "volatilityScore", "sentimentScore"))):
            for field in names:
                with self.subTest(scope=scope, field=field):
                    data, ref, grant = record()
                    packet = data["market"]["scores"] if scope == "market" else data["evidence"][0]["factors"]
                    del packet[field]
                    run = analyze(data, ref, NOW, grant)
                    row, = run["rows"]
                    self.assertEqual(row["status"], "observe")
                    if scope == "market":
                        self.assertEqual(len(run["regime"]["missing"]), 1)
                    else:
                        self.assertIn("缺证", str(row["partial_rules"]))

    def test_large_orders_use_their_own_bucket(self):
        from tianshu.shortline_research import _money
        data, ref, grant = record()
        stock, = data["evidence"]
        key = stock["entity_id"]
        data["observations"][0]["payload"]["reference_close_cny"] = ref["reference_closes"][key] = 9
        data["market"]["breadth"]["payload"].update(qualified_flat=0, qualified_up=1)
        bar = stock["bar"]["payload"]
        bar.update(upper_limit=11, lower_limit=8)
        del bar["limit_pct"]
        stock["wash"] = stock_packet(stock, sector=stock["sector"], sector_hot=False, negative_news=False,
            market_mean_pct=3, main_pct=1, main_net_cny=100_000, big_net_cny=-100_000, super_net_cny=200_000,
            flow_history=[])
        run = analyze(data, ref, NOW, grant)
        save(self.db, run, NOW)
        row, = run["rows"]
        result = public_pools(self.db, NOW, False, row["signal_id"], row["snapshot_id"])
        facts = values(result["rows"][0]["short_research"]["facts"])
        self.assertTrue(facts["ZJ-03"])
        self.assertNotIn("ZJ-04", facts)
        conflicting = dict(wash=stock["wash"]["payload"])
        self.assertIsNone(values(_money(row, [], conflicting, None, [dict(big_net_cny=20)]))["ZJ-03"])
        self.assertIsNone(values(_money(row, [], {}, None, [dict(big_net_cny=0)]))["ZJ-03"])
