"""Synthetic complete and conflicting closing receipts. No live observations."""

from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.test_auction import example, listed
from tests.test_frontier import SCAN, training
from tests.test_momentum import at
from tests.test_pool_input import project, DAY, NOW
from tests.test_pool_states import issue, state_record, KEY
from tianshu.archive import backup, save, list_runs
from tianshu.frontier import prepare_frontier
from tianshu.pipeline import analyze, _fingerprint
from tianshu.pool_archive import _previous, public_pools
from tianshu.pools import project_pools
from tianshu.relay import _environment, _experience, _fusion
from tianshu.session_store import ingest_session


def entry(key, n, sector):
    return dict(entity_id=key, sector=sector, streak=n, group=sector, sector_scope="included",
                theme="合成题材", basis_ref="closing-group", main_inflow_cny=10_000_000, main_pct=4,
                eligible_flow=True, shape=dict(state="not_used", evidence_ref="shape-log", model_digest=None))


def fields(records):
    return dict(current_seals=listed([v["entity_id"] for v in records]), boards=listed(records),
                market_inputs=dict(trade_date=DAY, beta_source="daily_beta", beta_pct=0,
                                   top_ratio_source="absent", top_ratio_pct=None, evidence_ref="reading"),
                experience=dict(target="ztNext", labels_through=at("15:00:00"), known_at=at("15:01:00"),
                                evidence_ref="private-buckets", buckets=listed([])))


def sample(levels, *, tied=False):
    run, packet, tape, histories = example(len(levels))
    records = []
    for i, (r, q, n) in enumerate(zip(run["rows"], tape["rows"], levels)):
        key = r["entity_id"]
        records.append(entry(key, n, r["sector"]))
        h = histories[key]
        for bar in h:
            bar.update(high="10.3", upper_limit="11" if bar["prior"] == "10" else "10.89", limit_pct=10)
        for j in range(1, n):
            prior = round(float(h[-1-j]["close"]) / 1.1, 2)
            h[-1-j].update(prior=str(prior), high=h[-1-j]["close"], upper_limit=h[-1-j]["close"],
                           low=str(prior), open=str(prior))
            h[-2-j].update(close=str(prior))
        if n > 1:
            for j in range(n, len(h)):
                h[-1-j].update(prior=str(prior), low=str(prior), high=str(prior), close=str(prior),
                               open=str(prior), upper_limit=str(round(prior*1.1, 2)))
        amount = 300_000_000 if tied else 300_000_000 + i
        h[-1].update(close="11", open="10", high="11", upper_limit="11", amount=amount,
                     turnover=4, float_cap_cny=5_000_000_000, snapshot_id=f"snapshot-{i}")
        r.update(price="11", bar=h[-1], snapshot_id=h[-1]["snapshot_id"],
                 amount=str(amount), turnover="4", patterns=[])
        relay = dict(confirmed_close=True, sealed=True, streak=n, previous_streak=n-1, sector_streak=max(levels),
                     amount_cny=r["amount"], seal_shares=10_000_000, breaks=0, first_at=at("10:00:00"))
        q.update(status="观察", kind="close", price="11", source_time=at("15:00:00"),
                 received_time=at("15:01:00"), relay=relay, valid_until=at("16:30:00"), events=[], focus=False)
    p = packet["payload"]
    for name in ("captured_at", "opening", "prior_seals", "source_order", "sectors"):
        del p[name]
    p.update(fields(records))
    return run, packet, tape, histories


def views(run, packet, tape, histories, model=None):
    source = {"relay": packet}
    if model is not None:
        source["frontier"] = model
    result = project_pools(run, market=source, session=tape, histories=histories, frontier=prepare_frontier(model, run))
    return {v["name"]: v for v in result}


def prepare(db, *, automatic=False, history=24):
    days = []
    day = DAY
    for _ in range(history):
        day = _previous(day)
        days.insert(0, day)
    for day in days:
        inputs = state_record(day)
        stamp = NOW
        if automatic:
            inputs[0]["mode"] = inputs[2]["mode"] = "daily"
            stamp = datetime.fromisoformat(inputs[1]["as_of"])
        save(db, analyze(*inputs[:2], stamp, inputs[2]), stamp)
    inputs = state_record(DAY)
    data, ref, grant = inputs
    stock, = data["evidence"]
    data["observations"][0]["payload"]["close_cny_unadjusted"] = ref["closes"][KEY] = 11
    stock["bar"]["payload"]["close"] = 11
    data["market"]["breadth"]["payload"].update(qualified_up=1, qualified_flat=0)
    data["market"]["relay"] = issue(inputs, **fields([entry(KEY, 1, stock["sector"])]))
    master = dict(grant["master"], known_at=at("09:00:00"), securities={KEY: dict(
        name=stock["name"], sector=stock["sector"], trade_status="active", is_st=False, tradable=True,
        reference_close_cny=10, limit_up_cny=11, limit_down_cny=9)})
    phase = "收盘及盘后"
    rights = dict(grant, master=master, calendar=dict(grant["calendar"], known_at=at("09:00:00"),
                  phase=phase, ordinary_session=True, rules_version="local"))
    board = dict(first_at=at("10:00:00"), last_at=at("10:00:00"), breaks=0, sealed=True,
                 seal_shares=10_000_000, previous_streak=0, sector_streak=1, amount_cny=stock["amount"])
    observation = dict(schema_version=0, entity_id=KEY, quality="available", source="unit-bars",
        source_time=at("15:00:00"), received_time=at("15:00:01"), payload=dict(
            trade_date=DAY, batch_id=ref["batch_id"], entity_id=KEY, kind="close", phase=phase,
            reference_close_cny=10, price_cny_unadjusted=11, evidence_ref="private-closing", board=board,
            upstream="unit-partition", valid_until=at("16:30:00")))
    tape = dict(trade_date=DAY, batch_id=ref["batch_id"], mode=data["mode"],
                as_of=at("15:02:00"), observations=[observation])
    if automatic:
        data["mode"] = grant["mode"] = data["market"]["relay"]["payload"]["mode"] = "daily"
        observation.pop("received_time")
        observation["source"] = ref["source"]
        observation["payload"]["upstream"] = ref["quote_origin"]["upstream"]
        return inputs, dict(calendar=dict(grant["calendar"], phase=phase, ordinary_session=True,
                                           rules_version="local"), master=master, observations=[observation])
    ingest_session(db, tape, rights, NOW)
    return inputs


class ClosingRelay(TestCase):
    def test_quant_mainline_shares_verified_boards_but_not_unknown_or_conflicting_sectors(self):
        db = Path(self.enterContext(TemporaryDirectory())) / "quant.sqlite"
        inputs = prepare(db, history=59)
        stock, = inputs[0]["evidence"]
        stock["bar"]["payload"]["volume"] = 31_000_000
        for case in ("original", "different_group", "conflict"):
            with self.subTest(case=case):
                variant = db.with_suffix("." + case)
                backup(db, variant)
                data, ref, grant = deepcopy(inputs)
                if case == "different_group":
                    data["market"]["relay"]["payload"]["boards"]["items"][0]["group"] = "其他题材"
                if case == "conflict":
                    bar = stock["bar"]
                    base = {k: bar["payload"][k] for k in (
                        "entity_id", "batch_id", "upstream", "trade_date", "known_at", "evidence_ref")}
                    data["evidence"][0]["pattern_inputs"] = dict(bar, payload=dict(
                        base, sector=stock["sector"], values={"sector_limit_count": 0}))
                result = project(variant, (data, ref, grant))
                rule = next(p for p in result["rows"][0]["patterns"] if p["name"] == "板块放量守六十日线")
                self.assertIs(rule["hit"], True if case == "original" else None)
                if case == "original":
                    for pool in result["pools"][1:3]:
                        self.assertIn(rule["name"], str(pool["members"]))
                if case == "conflict":
                    self.assertIn("冲突", rule["reasons"][-1])

    def test_automatic_daily_receipt_is_atomic_with_final_board_and_review(self):
        from unittest.mock import patch
        from tests.test_collection import feeds, inputs
        from tianshu.operations import verify_archive
        from tianshu.review import public_reviews
        from tianshu.scheduler import run
        db = Path(self.enterContext(TemporaryDirectory())) / "close.sqlite"
        (data, ref, grant), closing = prepare(db, automatic=True)
        now = datetime.fromisoformat(ref["as_of"])
        calls, replies = [], {}
        plan, _, _ = inputs(self.enterContext(feeds(replies, calls)))
        plan["routes"]["context"]["upstream"] = ref["quote_origin"]["upstream"]
        plan.update(closing_at="15:01:00", sources=grant["sources"], valid_until=grant["valid_until"])
        replies.update(context=dict(calendar=grant["calendar"], master=grant["master"], closing=closing),
                       daily=dict(snapshot=data, quote_origin=ref["quote_origin"]),
                       reference={k: ref[k] for k in ("benchmark", "closes", "reference_closes", "as_of", "session_close")})
        decision = analyze(data, ref, now, grant)
        for invalid in ("received_time", "source", "amount", "price", "status", "expiry"):
            changed = deepcopy(closing)
            tick, = changed["observations"]
            if invalid == "received_time":
                tick["received_time"] = at("15:00:03")
            if invalid == "source":
                tick["source"] = "unit-price"
            if invalid == "amount":
                tick["payload"]["board"]["amount_cny"] += 1
            if invalid == "price":
                tick["payload"]["price_cny_unadjusted"] = 10
            if invalid == "status":
                changed["master"]["securities"][KEY]["tradable"] = False
            if invalid == "expiry":
                tick["payload"]["valid_until"] = ref["as_of"]
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                save(db, decision, now, closing=dict(packet=changed, received=now, permit=grant,
                                                     upstream=ref["quote_origin"]["upstream"]))
        early = now - timedelta(minutes=7)
        self.assertEqual(run(db, plan, once=True, clock=lambda: early)["close"]["state"], "waiting")
        self.assertEqual([k for k, _ in calls], ["context"])
        with patch("tianshu.review.capture_review", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            run(db, plan, once=True, clock=lambda: now)
        self.assertEqual(verify_archive(db)["captures"], 0)
        self.assertEqual(len(list_runs(db, now)), 24)
        now += timedelta(seconds=10)
        self.assertEqual(run(db, plan, once=True, clock=lambda: now)["close"]["state"], "resume")
        self.assertEqual(run(db, plan, once=True, clock=lambda: now)["close"]["state"], "complete")
        self.assertEqual([name for name, _ in calls], ["context", "daily", "reference"])
        self.assertEqual(calls[0][1]["closing"], ["1"])
        self.assertEqual(verify_archive(db)["captures"], 1)
        review = public_reviews(db, now, False)[0]
        self.assertEqual(review["ladder"], [dict(streak=1, members=[KEY])])
        self.assertEqual(datetime.fromisoformat(review["session_at"]), early)
        row = list_runs(db, now)[0]["rows"][0]
        pools = public_pools(db, now, False, row["signal_id"], row["snapshot_id"])
        hit, = pools["pools"][17]["members"]
        self.assertEqual(hit["ranking_score"], 87)

    def test_previous_event_chain_is_checked_at_close_not_at_import_or_display(self):
        from tests.test_events import event_fixture, revision
        from tests.test_pool_input import score_packet
        from tests.test_study import study_fixture
        from tianshu.events import ingest_events
        from tianshu.review import public_reviews
        from tianshu.study import public_studies, save_study
        from tianshu.operations import verify_archive

        db = Path(self.enterContext(TemporaryDirectory())) / "prior.sqlite"
        (data, ref, grant), closing = prepare(db, automatic=True, history=26)
        stock, = data["evidence"]
        stock["research"] = [score_packet(stock, key, 65) for key in ("auctionQualityScore", "sectorHeatScore")]
        now = datetime.fromisoformat(ref["as_of"])
        run = analyze(data, ref, now, grant)
        row, = run["rows"]
        self.assertEqual(row["status"], "eligible")
        batch, rights = event_fixture(list_runs(db, now)[0])
        first, = batch["events"]
        correction = revision(first, "correct", "correct", "catalyst", "更正")
        withdrawal = revision(correction, "void", "withdraw", "unknown", "撤回")
        release = revision(withdrawal, "clear", "resolve", "resolved", "官方解除")
        rights["valid_until"] = (now + timedelta(hours=1)).isoformat()
        ingest_events(db, batch | dict(events=[first, correction, withdrawal]), rights, now - timedelta(minutes=15))
        for delta in (-1, 1):
            with self.subTest(release_seconds=delta):
                copy = db.with_name(f"event-{delta}.sqlite")
                backup(db, copy)
                stamp = now + timedelta(seconds=delta)
                ingest_events(copy, batch | dict(events=[release]), rights, stamp)
                end = max(now, stamp)
                save(copy, run, end, closing=dict(packet=closing, received=now - timedelta(minutes=7),
                     permit=grant, upstream=ref["quote_origin"]["upstream"]))
                view = public_pools(copy, end, False, row["signal_id"], row["snapshot_id"])
                pool = next(p for p in view["pools"] if p["name"] == "一进二")
                item, = pool["members"] + pool["inactive"]
                self.assertEqual((item["active"], bool(pool["members"]), pool["screen"][0]["hit"]), (delta < 0,) * 3)
                self.assertEqual((item["rank"], item["ranking_score"]), (1, 87))
                patterns = view["rows"][0]["patterns"]
                play = next(p for p in patterns if p["name"] == "一进二承接")
                self.assertIs(play["hit"], True if delta < 0 else None)
                self.assertTrue(next(p for p in patterns if p["name"] == "首板")["hit"])
                review = public_reviews(copy, end, False)[0]["rows"][0]
                self.assertEqual("战法 · 一进二承接" in review["research"], delta < 0)
                self.assertIn("首板", review["research"])
                if delta > 0:
                    self.assertTrue(play["risk_blocked"] and play["observed_hit"])
                    self.assertIn("关联事件风险未解除", play["reasons"][0])
                    self.assertIn("关联事件风险未解除", item["reasons"])
                    self.assertEqual(item["status"], "blocked")

                _, spec, permission = study_fixture()
                spec.update(mode="daily", start_date=DAY, end_date=DAY, horizons=[1], conditions=[])
                spec["calendar"].update(known_at=ref["as_of"], days={DAY: True})
                permission.update(mode="daily", start_date=DAY, through_date=DAY, valid_until=grant["valid_until"])
                key, _, _ = save_study(copy, spec, permission, end)
                report = public_studies(copy, end, False, key)
                factor, = [r for r in report["evaluation"]["factors"] if r["name"] == "一进二承接"]
                self.assertEqual((factor["total"], factor["hits"], factor["executable"]), (1, int(delta < 0), 0))
                verify_archive(copy)

    def test_published_second_board_cannot_contradict_an_existing_prior_close(self):
        from tianshu.operations import verify_archive
        from tianshu.review import public_reviews

        db = Path(self.enterContext(TemporaryDirectory())) / "published.sqlite"
        (data, ref, grant), closing = prepare(db, automatic=True, history=1)
        now = datetime.fromisoformat(ref["as_of"])
        prior = list_runs(db, now)[0]["rows"][0]["bar"]
        self.assertNotEqual(prior["close"], prior["upper_limit"])
        del data["market"]["relay"]
        stock, = data["evidence"]
        bar = stock["bar"]
        proof = {k: bar["payload"][k] for k in ("entity_id", "upstream", "trade_date", "batch_id",
                                              "known_at", "evidence_ref")}
        proof.update(archive="relay", level=2, target_level=3, sector=stock["sector"], market_height=2,
                     reasons=["合成接力归档"], valid_from=at("15:01:00"), valid_until=at("16:00:00"), revoked_at=None)
        stock["relay_review"] = bar | dict(payload=proof)
        closing["observations"][0]["payload"]["board"].update(previous_streak=1, sector_streak=2)
        receipt = dict(packet=closing, received=now - timedelta(minutes=7), permit=grant,
                       upstream=ref["quote_origin"]["upstream"])
        with self.assertRaisesRegex(ValueError, "收盘限价不符"):
            save(db, analyze(data, ref, now, grant), now, closing=receipt)
        self.assertEqual(len(list_runs(db, now)), 1)
        self.assertEqual(verify_archive(db)["captures"], 0)

        # An unsolicited ladder conflict without a relay claim cannot erase
        # the verified close, invent a different height or enter the review.
        del stock["relay_review"]
        run = analyze(data, ref, now, grant)
        save(db, run, now, closing=receipt)
        row, = run["rows"]
        view = public_pools(db, now, False, row["signal_id"], row["snapshot_id"])
        chart = next(p for p in view["pools"] if p["name"] == "涨停图谱")
        self.assertEqual((chart["state"], chart["missing"]), ("partial", 1))
        self.assertIn("板次待核", chart["members"][0]["reasons"][0])
        review = public_reviews(db, now, False)[0]
        self.assertEqual(review["ladder"], [])
        self.assertIsNone(review["rows"][0]["streak"])
        self.assertTrue(review["rows"][0]["board"]["sealed"])
        self.assertEqual(verify_archive(db)["captures"], 1)

    def test_original_caps_risk_no_backfill_and_no_second_ranking(self):
        data = sample([1] * 9 + [2, 3, 2, 2, 3, 2, 2, 7])
        run, packet, tape, _ = data
        run["rows"][0].update(status="blocked", reasons=["公告否决"])
        tape["rows"][9]["status"] = "风险拦截"
        before = deepcopy(data)
        pools = views(*data)
        first, relay, second = (pools[k] for k in ("一进二", "连板接力", "二进三"))
        self.assertEqual(data, before)
        self.assertEqual([r["signal_id"] for r in first["members"]], [f"s{i}" for i in range(1, 8)])
        self.assertEqual(first["inactive"][0]["signal_id"], "s0")
        self.assertEqual([r["signal_id"] for r in relay["members"]], [f"s{i}" for i in range(10, 15)])
        self.assertEqual(second["members"], [r for r in relay["members"] if r["level"] == 2])
        self.assertEqual([r["rank"] for r in second["members"]], [3, 4, 6])
        self.assertFalse(any(r["formal"] for r in relay["members"] + first["members"]))
        self.assertEqual(second["inactive"], relay["inactive"])
        self.assertIn("超出前 6", relay["screen"][-2]["reasons"][-1])
        self.assertIn("仅核首板", relay["screen"][-1]["reasons"][-1])
        self.assertNotIn("private-", str(pools))

        # An ordinary quote is not clearance of an earlier hard stop.
        run["rows"][9].update(status="eligible", reasons=[])
        tape["rows"][9].update(status="观察", risk_stop=dict(reasons=["个股风险分达到85"]))
        guarded = views(*data)
        self.assertEqual(guarded["连板接力"]["members"], relay["members"])
        self.assertEqual(guarded["二进三"]["inactive"], guarded["连板接力"]["inactive"])
        veto, = guarded["二进三"]["inactive"]
        self.assertEqual((veto["status"], veto["active"], veto["rank"]), ("blocked", False, 1))
        self.assertIn("个股风险分达到85", veto["reasons"])
        self.assertFalse(guarded["连板接力"]["screen"][0]["hit"])

    def test_equal_seals_do_not_take_each_others_roles_or_affect_an_independent_pool(self):
        data = sample([1, 2, 2], tied=True)
        for _ in range(2):
            result = views(*data)
            self.assertEqual(result["一进二"]["state"], "ready")
            for name in ("连板接力", "二进三"):
                self.assertEqual((result[name]["state"], result[name]["members"]), ("missing", []))
            for item in result["连板接力"]["screen"]:
                self.assertIsNone(item["hit"])
                self.assertIn("角色待核", " ".join(item["reasons"]))
            for field in ("boards", "current_seals"):
                data[1]["payload"][field]["items"].reverse()

    def test_role_and_mainline_filter_higher_board_penalty_and_exact_floor(self):
        data = sample([3])
        data[2]["rows"][0]["relay"]["breaks"] = 4
        item, = views(*data)["连板接力"]["members"]
        self.assertEqual(item["ranking_score"], 56)
        self.assertIn("扣 10 分", " ".join(item["reasons"]))
        data = sample([3, 7])
        data[2]["rows"][0]["relay"]["breaks"] = 6
        member, = views(*data)["连板接力"]["members"]
        self.assertEqual(member["ranking_score"], 55)
        data[2]["rows"][0]["relay"]["breaks"] = 7
        self.assertEqual(views(*data)["连板接力"]["members"], [])
        data = sample([1] * 6)
        records = data[1]["payload"]["boards"]["items"]
        for i, rec in enumerate(records):
            rec.update(group=f"组{i}", theme=f"题材{i}")
        first = views(*data)["一进二"]
        self.assertEqual(len(first["members"]), 5)
        self.assertIn("未入主流前五", first["screen"][-1]["reasons"][-1])
        for rec in records:
            rec.update(theme="同主线")
        self.assertEqual(len(views(*data)["一进二"]["members"]), 6)
        data[0]["rows"][5]["name"] = data[2]["rows"][5]["name"] = "*ST合成"
        self.assertEqual(len(views(*data)["一进二"]["members"]), 5)

    def test_incomplete_receipts_cannot_turn_into_zero_or_fill_missing_winners(self):
        run, packet, tape, histories = sample([1, 1, 2])
        data = run, packet, tape, histories
        p = packet["payload"]
        p["boards"]["items"][1]["shape"] = None
        first = views(*data)["一进二"]
        self.assertEqual((first["state"], first["members"]), ("missing", []))
        self.assertEqual(views(*data)["二进三"]["state"], "ready")
        p["experience"] = None
        self.assertEqual(views(*data)["二进三"]["state"], "missing")
        p["experience"] = fields([])["experience"]
        histories.clear()
        self.assertEqual(views(*data)["连板接力"]["state"], "missing")
        p["boards"]["count"] += 1
        self.assertEqual(views(*data)["一进二"]["state"], "missing")
        run, packet, tape, histories = sample([1])
        self.assertEqual(views(run, packet, None, histories)["一进二"]["state"], "missing")
        relay = views(run, packet, tape, histories)["连板接力"]
        self.assertEqual((relay["state"], relay["members"]), ("ready", []))

    def test_empirical_fallback_refutation_clamps_and_market_path(self):
        proof = fields([])["experience"]
        proof["buckets"] = listed([dict(group="未启动类", center=80, hits=12, samples=20, days=5),
                                   dict(group="全部", center=80, hits=30, samples=150, days=3)])
        table = _experience(proof, NOW)
        self.assertEqual(_fusion(80, 0, table)[0], 73)
        # Own group no longer qualifies. Overall sample applies both penalties.
        self.assertEqual(_fusion(80, 0, table | {("未启动类", 80): (20, 4, 60)})[0], 39)
        self.assertEqual(_fusion(80, 0, {("全部", 80): (80, 2, 55)})[0], 70)
        self.assertEqual(_fusion(80, 0, {("全部", 80): (80, 2, 56)})[0], 80)
        self.assertEqual([_fusion(55, v, {})[0] for v in (-30, 30)], [43, 67])
        market = fields([])["market_inputs"]
        self.assertEqual(_environment(market, DAY), (0, 0))
        with self.assertRaises(ValueError):
            _environment(market | dict(top_ratio_pct=80), DAY)
        with self.assertRaises(ValueError):
            _experience(proof | dict(target="ztToday"), NOW)
        with self.assertRaises(ValueError):
            _experience(proof | dict(known_at=at("16:01:00")), NOW)

    def test_shape_identity_and_cross_channel_contradictions(self):
        data = sample([1])
        run, packet, tape, histories = data
        p = packet["payload"]
        board, = p["boards"]["items"]
        model = training(SCAN)
        board["shape"].update(state="used", model_digest=_fingerprint(model))
        self.assertEqual(views(*data)["一进二"]["state"], "missing")
        base = {k: p[k] for k in ("trade_date", "batch_id", "entity_id", "known_at", "upstream", "evidence_ref")}
        frozen = packet | dict(payload=dict(base, universe=list(histories), models={SCAN: model}))
        self.assertIn("形态修正", " ".join(views(*data, frozen)["一进二"]["members"][0]["reasons"]))
        board["shape"]["model_digest"] = "b" * 64
        with self.assertRaises(ValueError):
            views(*data, frozen)
        for change in (dict(streak=3), dict(main_pct=-1), dict(sector="另一个"),
                       dict(eligible_flow=1), dict(main_inflow_cny=500_000_000)):
            with self.subTest(change=change), self.assertRaises(ValueError):
                p["boards"] = listed([board | change])
                views(*data)
        p["boards"] = listed([board])
        tape["rows"][0]["relay"]["sector_streak"] = 2
        with self.assertRaises(ValueError):
            views(*data)

    def test_local_archive_provenance_conflict_rollback_and_restore(self):
        with TemporaryDirectory() as folder:
            db = Path(folder) / "lab.sqlite"
            inputs = prepare(db)
            for mode in ("unlicensed", "contradiction", "wrong-day"):
                changed = deepcopy(inputs)
                packet = changed[0]["market"]["relay"]
                if mode == "unlicensed":
                    packet["source"] = "other"
                if mode == "contradiction":
                    packet["payload"]["boards"]["items"][0]["streak"] = 2
                if mode == "wrong-day":
                    packet["payload"]["market_inputs"]["trade_date"] = _previous(DAY)
                with self.subTest(mode=mode), self.assertRaises(ValueError):
                    project(db, changed)
            self.assertEqual(len(list_runs(db, NOW)), 24)
            view = project(db, inputs)
            hit, = view["pools"][17]["members"]
            self.assertEqual(hit["ranking_score"], 87)
            self.assertIn("基础 63", " ".join(hit["reasons"]))
            saved = db.with_suffix(".backup")
            backup(db, saved)
            row = view["rows"][0]
            self.assertEqual(public_pools(saved, NOW, False, row["signal_id"], row["snapshot_id"]), view)
