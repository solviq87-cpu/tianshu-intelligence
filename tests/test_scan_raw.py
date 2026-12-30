"""Isolated raw-input checks, using synthetic daily bars and dated flows only."""

from copy import deepcopy
from decimal import Decimal
from unittest import TestCase

from tianshu.facts import _previous
from tianshu.pools import project_pools
from tests.test_system_picks import DAY, at, listed


def sample():
    days = [DAY]
    for _ in range(94):
        days.insert(0, _previous(days[0]))
    rows, quotes, histories = [], [], {}
    # Gradual rises, a fast run-up, a declining close and a cap exclusion.
    for i, changes in enumerate(([8, 9, 12, 13, 23], [0, 0, 8, 9, 8], [10, 7, 9, 20, 25],
                                 [45, 45, 45, 45, 45], [-25, -25, -25, -25, -25], [5]*5)):
        key = f"SH:stock:9900{i:02}"
        bars = histories[key] = []
        cents = 1000
        for day, change in zip(days, [0]*90 + changes):
            prior = cents
            cents += change
            def money(n):
                return str(Decimal(n)/100)
            bars.append(dict(entity_id=key, trade_date=day, prior=money(prior), close=money(cents),
                             open=money(prior), high=money(max(cents, prior)+8), low=money(min(cents, prior)-8),
                             volume=30000000, amount=300000*cents, turnover=6, limit_pct=10))
        last = bars[-1]
        rows.append(dict(entity_id=key, price=last["close"], prior=last["prior"], name=f"合成{i}", sector="合成",
                         signal_id=f"sig{i}", bar=last, source_time=at("15:00"), status="eligible",
                         turnover="6", amount=str(last["amount"]), reasons=[],
                         risk=[[field, "clear", "合成"] for field in ("市场", "板块", "公告")]))
        main = (12, 6, 4, 14, -5, 9)[i]
        net = last["amount"] * main // 100
        quotes.append(dict(entity_id=key, listed_on="2020-01-02", float_cap_cny=5000000*cents if i != 5 else 3000000000,
                           main_pct=main, main_inflow_cny=net, funds=[
                               dict(trade_date=d, main_net_cny=net, big_net_cny=net, super_net_cny=0)
                               for d in days[-3:]]))
    run = dict(mode="synthetic", trade_date=DAY, batch_id="batch", as_of=at("16:00"), rows=rows,
               breadth=dict(universe_size=len(rows), qualified_observed=len(rows)))
    base = dict(entity_id="CN:market:A", mode="synthetic", trade_date=DAY, batch_id="batch", upstream="sample",
                evidence_ref="sample", known_at=at("15:40"), universe_count=len(rows), observed_count=len(rows),
                current_seals=listed([]))
    def packet(**fields):
        return dict(schema_version=0, entity_id="CN:market:A", quality="available", source="synthetic",
                    source_time=at("15:20"), received_time=at("15:30"), payload=dict(base, **fields))
    market = dict(system_picks=packet(raw_scan=dict(universe=listed(quotes), model_state="cold")),
                  shortline=packet(previous_date=days[-2], previous_seals=listed([]), preselection=None,
                                   limit_down_count=0, candidates=None))
    return run, market, histories


def project(run, market, histories):
    pools = project_pools(run, market=market, histories=histories, previous_day=_previous(DAY))
    return {p["name"]: p for p in pools}


def preselected():
    """Separate earlier publication with complete synthetic coverage and price evidence."""
    run, market, history = sample()
    raw = market["system_picks"]["payload"]["raw_scan"]
    for stock in raw["universe"]["items"]:
        stock["float_cap_cny"] = 3000000000
    stages, entries = [], []
    for i, row in enumerate(run["rows"]):
        ref = f"synthetic-pre-{i}"
        stages.append(dict(entity_id=row["entity_id"], evidence_ref=ref, stage="published" if i < 2 else "excluded"))
        if i < 2:
            entries.append(dict(entity_id=row["entity_id"], name=row["name"], quote_at=at("10:15"),
                                price_cny=row["prior"], evidence_ref=ref))
    original = market["system_picks"]
    payload = {k: original["payload"][k] for k in ("mode", "trade_date", "batch_id", "entity_id", "upstream")}
    payload.update(evidence_ref="synthetic-prior", known_at=at("10:17"), stages=listed(stages),
                   preselection=listed(entries[::-1]))
    raw["preselection_state"] = original | dict(source_time=at("10:15"), received_time=at("10:16"), payload=payload)
    return run, market, history


class RawScan(TestCase):
    def test_preselection_survives_only_a_proven_empty_final_scan(self):
        run, market, history = preselected()
        before = deepcopy((run, market, history))
        pools = project(run, market, history)
        self.assertEqual((run, market, history), before)
        self.assertEqual(pools["系统精选"]["members"], [])
        self.assertEqual(pools["重点跟踪"]["members"], [])
        short = pools["短线信号"]
        self.assertEqual([r["signal_id"] for r in short["members"]], ["sig1", "sig0"])
        self.assertIn("原预选", short["reason"])
        self.assertIn("10:17", short["reason"])
        run["rows"][1].update(status="blocked", reasons=["公告硬风险"])
        short = project(run, market, history)["短线信号"]
        self.assertEqual([r["signal_id"] for r in short["members"]], ["sig0"])
        self.assertIn("公告硬风险", short["inactive"][0]["reasons"])
        raw = market["system_picks"]["payload"]["raw_scan"]
        raw["universe"]["items"][2]["float_cap_cny"] = 5_000_000_000
        short = project(run, market, history)["短线信号"]
        self.assertEqual([r["signal_id"] for r in short["members"]], ["sig2"])
        self.assertNotIn("原预选", short["reason"])

    def test_preselection_needs_earlier_provenance_and_never_takes_a_manual_rank(self):
        for bad in ("date", "mode", "batch", "late", "upstream", "source", "price", "phase", "evidence", "rank", "mixed"):
            run, market, history = preselected()
            obs = market["system_picks"]["payload"]["raw_scan"]["preselection_state"]
            p = obs["payload"]
            item = p["preselection"]["items"][0]
            if bad == "date":
                p["trade_date"] = "2026-12-28"
            elif bad == "mode":
                p["mode"] = "daily"
            elif bad == "batch":
                p["batch_id"] = "another"
            elif bad == "late":
                p["known_at"] = at("15:20")
            elif bad == "upstream":
                p["upstream"] = "other"
            elif bad == "source":
                obs["source"] = "other"
            elif bad == "price":
                item["price_cny"] = 1
            elif bad == "phase":
                item["quote_at"] = at("01:00")
            elif bad == "evidence":
                item["evidence_ref"] = "forged"
            elif bad == "rank":
                item["rank"] = 1
            else:
                market["shortline"]["payload"]["preselection"] = listed([])
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                project(run, market, history)
        run, market, history = preselected()
        obs = market["system_picks"]["payload"]["raw_scan"]["preselection_state"]
        obs["payload"]["stages"]["count"] += 1
        pools = project(run, market, history)
        self.assertEqual((pools["短线信号"]["state"], pools["系统精选"]["state"]), ("missing", "ready"))

    def test_warning_names_and_unverified_scope_do_not_enter_system_picks(self):
        run, market, history = sample()
        run["rows"][0]["name"] = "ＸＤ＊ＳＴ合成"
        pools = project(run, market, history)
        for name in ("系统精选", "重点跟踪", "短线信号"):
            self.assertNotIn("sig0", [r["signal_id"] for r in pools[name]["members"]])
        run["rows"][1]["risk"][2][0] = "板块"
        self.assertEqual(project(run, market, history)["系统精选"]["state"], "missing")
        raw = market["system_picks"]["payload"]["raw_scan"]
        raw["universe"]["items"][1]["funds"][1]["big_net_cny"] = -900000000
        with self.assertRaisesRegex(ValueError, "成交额"):
            project(run, market, history)

    def test_union_screening_does_not_fall_back_to_all_stocks(self):
        from tianshu.daily_patterns import analyze_patterns
        run, market, histories = sample()
        packet = market["system_picks"]
        raw = packet["payload"]["raw_scan"]
        raw["flow_gate"] = dict(threshold_pct=6, known_at=at("15:10"), evidence_ref="unit",
                                sectors=listed([dict(name="合成", main_inflow_cny=123)]))
        catch = market["catchup"] = deepcopy(packet)
        del catch["payload"]["raw_scan"]
        catch["payload"]["sectors"] = listed([])
        for row, item in zip(run["rows"], raw["universe"]["items"]):
            features = dict(float_cap_cny=item["float_cap_cny"], main_inflow_cny=item["main_inflow_cny"],
                            main_inflow_3d_cny=sum(f["main_net_cny"] for f in item["funds"]),
                            streak=0, sector_limit_count=0, sector_pct=2, auction_price=row["prior"],
                            auction_minutes=[dict(time=t, price=row["prior"], volume=v)
                                             for t, v in (("09:19", 100), ("09:23", 110), ("09:25", 200))],
                            auction_amount_cny=500_000, breaks=0, seal_amount_cny=0, whale=True, whale_net_cny=200_000_000)
            row["patterns"] = analyze_patterns(row, histories[row["entity_id"]], features,
                                               as_of=run["as_of"], trade_date=run["trade_date"])
        pools = project(run, market, histories)

        actual = pools["十四条件"]
        self.assertEqual((actual["state"], actual["scanned"]), ("ready", 3))
        self.assertEqual([(r["signal_id"], r["hits"]) for r in actual["members"]],
                         [("sig0", 6), ("sig1", 6), ("sig3", 6)])
        raw["flow_gate"]["threshold_pct"] = 14
        self.assertEqual([r["signal_id"] for r in project(run, market, histories)["十四条件"]["members"]], ["sig1"])
        del market["catchup"]
        actual = project(run, market, histories)["十四条件"]
        self.assertEqual((actual["state"], actual["members"]), ("missing", []))

    def test_cold_publication_risk_veto_and_distinct_rankings(self):
        args = sample()
        before = deepcopy(args)
        result = project(*args)
        self.assertEqual(args, before)
        picks, short = result["系统精选"], result["短线信号"]
        self.assertEqual([r["signal_id"] for r in picks["members"]], ["sig0", "sig1", "sig2"])
        self.assertEqual([r["signal_id"] for r in short["members"]], ["sig0", "sig2", "sig1"])
        # Checked against the fixed pure calculations at 9afcee50.
        self.assertEqual([(r["entity_id"][-1], r["base"], r["chip"], r["low"], r["score"],
                           r.get("gate_tenths")) for r in picks["scan"]], [
            ("3", 77, 2, 0, 79, 520), ("0", 77, 2, 0, 79, 768), ("1", 69, 2, 8, 79, 728),
            ("2", 69, 2, 0, 71, 768), ("4", 28, 0, 8, 36, None)])
        self.assertEqual(picks["scan"][0]["stage"], "高位加速")
        self.assertTrue(picks["scan"][0]["veto"])
        self.assertEqual(picks["scan"][1]["dims"], dict(trend=94, fund=74, position=70, support=62))
        self.assertEqual(picks["scan"][1]["paths"], ["温和连阳", "高换手", "碎阳向上", "主力吸筹", "大单流入"])
        args[0]["rows"][0]["risk"][2][1] = "block"
        args[0]["rows"][0]["status"] = "blocked"
        result = project(*args)
        self.assertEqual([r["signal_id"] for r in result["系统精选"]["members"]], ["sig1", "sig2"])
        self.assertEqual(result["短线信号"]["inactive"][0]["signal_id"], "sig0")

    def test_missing_model_window_and_forged_results(self):
        run, market, history = sample()
        raw = market["system_picks"]["payload"]["raw_scan"]
        raw["model_state"] = "trained"
        self.assertEqual(project(run, market, history)["系统精选"]["state"], "missing")
        raw["model_state"] = "cold"
        key = run["rows"][0]["entity_id"]
        self.assertEqual(project(run, market, history | {key: history[key][1:]})["短线信号"]["state"], "missing")
        market["shortline"]["payload"]["candidates"] = listed([])
        with self.assertRaises(ValueError):
            project(run, market, history)
        market["shortline"]["payload"]["candidates"] = None
        raw["universe"]["items"][0]["score"] = 99
        with self.assertRaises(ValueError):
            project(run, market, history)


def up3_example():
    from tests.test_frontier import training, SCAN
    run, market, history = sample()
    packet = market["system_picks"]
    packet["payload"]["raw_scan"]["model_state"] = "up3-only"
    model = training(SCAN)
    # Create a distinct second-target interaction from the verified count margins.
    for counts in [model["totals"], *(cell["counts"] for cell in model["cells"])]:
        counts[1], counts[2] = counts[2], counts[1]
    payload = {k: v for k, v in packet["payload"].items()
               if k not in ("raw_scan", "universe_count", "observed_count", "current_seals", "mode")}
    payload.update(universe=[r["entity_id"] for r in run["rows"]], models={SCAN: model})
    market["frontier"] = packet | {"payload": payload}
    return run, market, history


class SameBatchModel(TestCase):
    def test_no_silent_downgrade_or_score_override(self):
        from tianshu.frontier import prepare_frontier
        run, market, histories = up3_example()
        self.assertEqual(project(run, market, histories)["系统精选"]["state"], "missing")
        ctx = prepare_frontier(market["frontier"], run)
        pools = project_pools(run, market=market, histories=histories, frontier=ctx, previous_day=_previous(DAY))
        picks = next(p for p in pools if p["name"] == "系统精选")
        self.assertEqual([(s["entity_id"][-1], s["score"]) for s in picks["scan"]],
                         [("0", Decimal("79.3")), ("1", Decimal("79.3")), ("3", 72),
                          ("2", Decimal("71.3")), ("4", 36)])
        self.assertEqual(picks["scan"][2]["up3_adjustment"], -7)
        self.assertTrue(picks["scan"][2]["veto"])
        self.assertEqual([p["signal_id"] for p in picks["members"]], ["sig0", "sig1", "sig2"])
        with self.assertRaises(ValueError):
            project_pools(run, market=market, histories=histories, frontier=ctx | dict(signals={}))

    def test_empty_final_requires_confirmed_no_previous_preselection(self):
        run, market, history = sample()
        raw = market["system_picks"]["payload"]["raw_scan"]
        for stock in raw["universe"]["items"]:
            stock["float_cap_cny"] = 3000000000
        self.assertEqual(project(run, market, history)["短线信号"]["state"], "missing")
        raw["preselection_state"] = "initial"
        short = project(run, market, history)["短线信号"]
        self.assertEqual((short["state"], short["members"]), ("ready", []))
