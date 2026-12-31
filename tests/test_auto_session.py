"""Whole worker, real loopback HTTP and fictitious trading clock. No external requests."""
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch
from unittest import TestCase

from contracts.observation import parse_timestamp
from tests.test_active_refresh import opening_source
from tests.test_collection import feeds, inputs, endpoint
from tests.test_refresh import Clock, seed
from tests.test_session import A, B, C, level_watch_fixture, packet, ts
from tianshu.pipeline import _canonical
from tianshu.scheduler import run
from tianshu.session_store import public_session


def wire(p):
    return {k: v for k, v in p.items() if k != "received_time"}


def live_profile(url, snapshot, permit):
    plan, _, _ = inputs(url)
    plan.update(batch_id=permit["batch_id"], sources=sorted(set(plan["sources"] + permit["sources"])),
                valid_from=ts("08:00:00"), valid_until=ts("18:00:00"))
    plan["routes"].update(context=endpoint(url+"context", "unit-book", "unit-book"),
                          primary=endpoint(url+"primary", "unit-quote", "unit-origin"),
                          fallback=endpoint(url+"fallback", "unit-fill", "unit-other"))
    plan["intraday"] = dict(prepare_at="09:00", tick_seconds=1, context_seconds=600,
                       trip_after=3, base_seconds=2, probe_size=1,
                       focus=snapshot["focus"], refresh=snapshot["refresh"])
    if "clock_policy" in permit:
        plan["intraday"]["clock_policy"] = permit["clock_policy"]
    return plan


class SectorPriorityTests(TestCase):
    def test_exit_and_reentry_use_the_last_source_change_for_automatic_focus(self):
        from tests.test_refresh import controls
        from tests.test_rotation import analyzed_linkage, linkage_fixture
        from tianshu.archive import save
        from tianshu.refresh import refresh_source
        from tianshu.session_store import ingest_session

        for case in ("sector", "level", "reentered"):
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                db = Path(tmp) / "local.sqlite"
                if case == "sector":
                    prior = analyzed_linkage(linkage_fixture()[1], daily=True)
                    save(db, prior, parse_timestamp(prior["as_of"]))
                    data, permit, now = seed()
                    data["observations"] = []
                    permit["master"]["securities"][A].update(name="合成609999", sector="甲组",
                        reference_close_cny=11, limit_down_cny=10, limit_up_cny=12)
                else:
                    data, permit, now = level_watch_fixture()
                data.update(focus=[], suspected=[])
                data["refresh"].update(focus_seconds=30, priority_seconds=10,
                                       limits=dict(focus=1, market=0, event=0))
                # The add arrives last. Only a genuinely newer change can replace an exit.
                back = case == "reentered"
                events = [packet(A, "09:59:45", "focus_out", "移出", end="10:15:00" if back else "10:00:01"),
                          packet(A, "09:59:50" if back else "09:59:42", "focus_in", "进入", receipt="09:59:55")]
                for item in events:
                    item.update(source="unit-quote")
                    item["payload"].update(upstream="unit-origin")
                data["observations"].extend(events)
                ingest_session(db, data, permit, now)
                clock = Clock("10:00:10.5")
                row = public_session(db, clock(), False)["rows"][0]
                self.assertEqual(row["events"][-1]["focus_state"], "跟踪中" if back else "已退出")
                self.assertEqual(row["focus"], back)
                self.assertFalse(row.get("sector_watch") or row["formal"])
                self.assertEqual(bool(row.get("level_watch")), back)
                calls = []
                policy = controls()
                policy.pop("fallback")
                refresh_source(db, policy, lambda _, ids: calls.append(ids) or [], clock=clock)
                self.assertEqual(calls, [[A]] if back else [])

    def test_replaced_grant_cancels_prepared_level_check_before_request(self):
        from tests.test_refresh import controls
        from tianshu.refresh import _Round
        from tianshu.session_store import ingest_session
        db = Path(self.enterContext(TemporaryDirectory())) / "local.sqlite"
        data, grant, now = level_watch_fixture()
        ingest_session(db, data, grant, now)
        clock = Clock("10:00:05")
        prepared = _Round(db, controls(), clock)
        self.assertTrue(prepared.view["rows"][0]["level_watch"])
        updated = data | dict(as_of=ts("10:00:05.1"))
        ingest_session(db, updated, grant | dict(valid_until=ts("10:00:06")), parse_timestamp(updated["as_of"]))
        clock.time += timedelta(seconds=2)
        with self.assertRaisesRegex(ValueError, "盘中批次已变化"):
            prepared.run(fetch=lambda *_: self.fail("已撤回授权，不得再补证"))

    def test_slow_personal_batch_rechecks_authority_and_new_events_before_sector_followup(self):
        from tests.test_events import event_fixture
        from tests.test_refresh import controls
        from tests.test_rotation import analyzed_linkage, linkage_fixture
        from tianshu.archive import save
        from tianshu.events import ingest_events
        from tianshu.pipeline import analyze
        from tianshu.refresh import refresh_source
        from tianshu.session_store import ingest_session

        for case in ("unchanged", "expired", "event", "personal"):
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                db = Path(tmp) / "local.sqlite"

                def licensed(data, ref, at, permit):
                    if case in ("expired", "personal"):
                        permit["valid_until"] = ts("10:00:01")
                    return analyze(data, ref, at, permit)

                with patch("tianshu.pipeline.analyze", licensed):
                    prior = analyzed_linkage(linkage_fixture()[1], daily=True)
                save(db, prior, parse_timestamp(prior["as_of"]))
                data, grant, now = seed()
                data.update(observations=[], focus=[A, B] if case == "personal" else [B], suspected=[])
                data["refresh"].update(batch_size=1, limits=dict(focus=2, market=0, event=0), after={"focus": A})
                grant["master"]["securities"][A].update(name="合成609999", sector="甲组", reference_close_cny=11,
                                                        limit_down_cny=10, limit_up_cny=12)
                ingest_session(db, data, grant, now)
                calls, clock, policy = [], Clock("10:00:00"), controls()
                policy.pop("fallback")

                def fetch(route, entities):
                    e, = entities
                    calls.append(e)
                    if e == B:
                        clock.time += timedelta(seconds=2)
                        if case == "event":
                            batch, permit = event_fixture(prior)
                            batch["events"][0].update(entity_id=A, sector="甲组")
                            ingest_events(db, batch, permit, clock())
                    price = 11 if e == A else 100
                    q = packet(e, "10:00:01", "trade", price)
                    q.update(source="unit-quote", received_time=clock().isoformat())
                    q["payload"].update(upstream="unit-origin", reference_close_cny=price)
                    return [q]

                result = refresh_source(db, policy, fetch, clock=clock)
                self.assertEqual(calls, [B, A] if case in ("unchanged", "personal") else [B])
                self.assertEqual(result["accepted"], len(calls))
                self.assertNotIn(A, result["waiting"])
                row = public_session(db, clock(), False)["rows"][0]
                self.assertEqual(bool(row.get("sector_watch")), case == "unchanged")
                self.assertEqual(row.get("event_hold") == "block", case == "event")

    def test_same_round_hard_veto_stops_only_the_automatic_watch(self):
        from tests.test_refresh import controls
        from tests.test_rotation import analyzed_linkage, linkage_fixture
        from tests.test_session_signals import preseal_frame
        from tianshu.archive import save
        from tianshu.refresh import refresh_source
        from tianshu.session_store import ingest_session
        db = Path(self.enterContext(TemporaryDirectory())) / "local.sqlite"
        _, source = linkage_fixture()
        # Match the intraday fixture's identity and previous close exactly.
        for row in source["rows"]:
            if row["sector"] == "甲组":
                row.update(sector="样本行业")
            if row["entity_id"] == A:
                row.update(name="合成0", price="10", prior="9.09", amount="60000000")
                row["bar"].update(open="10", high="10", low="10", close="10", upper_limit="10", lower_limit="8.18")
        sizes = source["context"]["sector_sizes"]
        sizes["样本行业"] = sizes.pop("甲组")
        prior = analyzed_linkage(source, daily=True)
        save(db, prior, parse_timestamp(prior["as_of"]))
        data, grant, now = preseal_frame()
        data.update(focus=[])
        data["refresh"]["limits"].update(event=0, market=0, focus=1)
        screen = data.pop("screen")
        screen["payload"]["confirmation"]["securities"][A]["riskScore"] = 85
        ingest_session(db, data, grant, now)
        self.assertEqual(public_session(db, now, False)["refresh"]["batches"], [dict(lane="focus", entities=[A])])
        clock = Clock("10:00:00")
        result = refresh_source(db, controls(), lambda *_: self.fail("风险已到，不能继续补取"),
                                clock=clock, events=[screen])
        self.assertEqual((result["screens"], result["rejected"]), (1, 0))
        self.assertFalse(public_session(db, clock(), False)["rows"][0].get("sector_watch"))


class SessionWorkerTests(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "local.sqlite"
        self.values, self.calls = {}, []
        self.url = self.enterContext(feeds(self.values, self.calls))
        data, self.permit, _ = seed()
        data["refresh"].update(batch_size=3, limits={"event": 2, "focus": 2, "market": 3})
        self.plan = live_profile(self.url, data, self.permit)
        self.clock = Clock("10:00:02")
        self.values.update(context=self.metadata, primary=self.primary, fallback=self.fallback)

    def metadata(self, query):
        p = self.permit
        result = dict(calendar=dict(p["calendar"], phase=query["phase"][0]), master=p["master"])
        if "market_roster" in p:
            result["market_roster"] = p["market_roster"]
            result["clock_samples"] = self.samples
        return result

    def quote(self, e, price, backup=False, stamp=None):
        at = stamp or (self.clock.time-timedelta(seconds=1)).strftime("%H:%M:%S")
        p = wire(packet(e, at, "trade", price))
        p["source"] = "unit-fill" if backup else "unit-quote"
        p["payload"]["upstream"] = "unit-other" if backup else "unit-origin"
        return p

    def primary(self, query):
        return [self.quote(e, 105) for e in query["entity_id"] if e != C]

    def fallback(self, query):
        return [self.quote(e, 102, True) for e in query["entity_id"]]

    def cycle(self):
        return run(self.db, self.plan, clock=self.clock, once=True)

    def test_sector_uses_spare_budget_only_for_the_next_same_named_security(self):
        from tests.test_rotation import analyzed_linkage, linkage_fixture
        from tianshu.archive import save
        from tianshu.review import market_watch
        from tianshu.operations import _read
        from tianshu.session_store import _apply_priorities
        from tianshu.session import _refresh
        _, prior = linkage_fixture()
        run = analyzed_linkage(prior, daily=True)
        save(self.db, run, parse_timestamp(run["as_of"]))
        stocks = self.permit["master"]["securities"]
        stocks[A].update(name="合成609999", sector="甲组", reference_close_cny=11,
                         limit_up_cny=12, limit_down_cny=10)
        with _read(self.db) as con:
            self.assertEqual(market_watch(con, self.clock(), stocks), {A})
            for change in (dict(name="更名"), dict(sector="换组"), dict(reference_close_cny=10),
                           dict(is_st=True), dict(tradable=False), dict(trade_status="suspended")):
                with self.subTest(change=change), patch.dict(stocks[A], change):
                    self.assertFalse(market_watch(con, self.clock(), stocks))
            self.assertFalse(market_watch(con, self.clock()+timedelta(days=1), stocks))

        def primary(query):
            self.assertEqual(query["entity_id"], [A])
            receipt = self.quote(A, 11)
            receipt["payload"]["reference_close_cny"] = 11
            return [receipt]

        intraday = self.plan["intraday"]
        intraday["focus"] = []
        intraday["refresh"]["limits"].update(event=0, market=0, focus=1)
        self.values["primary"] = primary
        self.assertEqual(self.cycle()["session"]["accepted"], 1)
        self.assertEqual([q["entity_id"] for k, q in self.calls if k == "primary"], [[A]])
        view = public_session(self.db, self.clock(), False)
        rows = {r["entity_id"]: r for r in view["rows"]}
        self.assertTrue(rows[A]["sector_watch"])
        self.assertFalse(rows[A]["focus"] or rows[A]["formal"] or rows[B].get("priority"))
        self.assertFalse(view["refresh"]["batches"])
        self.assertFalse(self.cycle()["session"]["accepted"])
        self.assertEqual(len([k for k, _ in self.calls if k == "primary"]), 1)
        rows[A].update(age_ms=20000, price=None)
        rows[C]["focus"] = True
        scheduled = _refresh(list(rows.values()), intraday["refresh"], self.clock()+timedelta(seconds=20))
        self.assertEqual(scheduled["batches"], [{"lane": "focus", "entities": [C]}])
        for vetoes, holds in (({A: ["risk"]}, {}), ({}, {A: "block"})):
            row = {k: v for k, v in rows[A].items() if k not in ("priority", "sector_watch")}
            row["level_watch"] = {"expires_at": ts("10:00:14")}
            _apply_priorities([row], (set(), {A}, vetoes, holds, self.clock()+timedelta(seconds=30)), self.clock())
            self.assertFalse(row.get("priority") or row.get("sector_watch") or row.get("level_watch"))

    def test_trend_member_enters_next_session_only_with_spare_budget_and_live_approvals(self):
        import json
        from decimal import Decimal
        from tests.test_pool_input import record, stock_packet, _previous
        from tests.test_session import DAY
        from tianshu.auto_close import auto_close
        from tianshu.operations import _read
        from tianshu.review import public_reviews, session_watches
        from tianshu.session import _refresh
        from tianshu.session_store import _apply_priorities, _priorities

        days = [_previous(DAY)]
        for _ in range(59):
            days.insert(0, _previous(days[0]))
        for day in days:
            data, ref, grant = json.loads(json.dumps(record(day)).replace("SZ:stock:990099", A))
            data["mode"] = grant["mode"] = "daily"
            if day == days[0]:
                grant["valid_until"] = ts("10:00:12")
            row, = data["evidence"]
            del row["factors"]
            data["market"]["scores"] = {}
            bar = row["bar"]["payload"]
            bar.update(high=Decimal("10.04"), low=Decimal("9.96"))
            if day == days[-1]:
                price = Decimal("10.30")
                data["observations"][0]["payload"]["close_cny_unadjusted"] = ref["closes"][A] = price
                bar.update(high=price, close=price)
                row["pattern_inputs"] = stock_packet(row, sector=row["sector"], values=dict(main_inflow_cny=100000))
                data["market"]["breadth"]["payload"].update(qualified_up=1, qualified_flat=0)
            result = auto_close(self.db, grant, dict(daily=data, reference=ref).__getitem__,
                                clock=lambda: parse_timestamp(ref["as_of"]))
            self.assertEqual((result["state"], result["eligible"]), ("new", 0))
        review = public_reviews(self.db, self.clock(), False)[0]["rows"][0]
        self.assertEqual(review["trend_watch"]["pools"], ["趋势轨道"])
        self.assertFalse(review["candidate"])
        stocks = self.permit["master"]["securities"]
        stocks[A].update(name=row["name"], sector=row["sector"], reference_close_cny=price,
                         limit_up_cny=11, limit_down_cny=10)
        with _read(self.db) as con:
            for change in (dict(name="更名"), dict(trade_status="suspended"), dict(reference_close_cny=10)):
                with patch.dict(stocks[A], change):
                    self.assertFalse(session_watches(con, self.clock(), stocks)[2])

        def primary(query):
            self.assertEqual(query["entity_id"], [A])
            receipt = self.quote(A, 10)
            receipt["payload"]["reference_close_cny"] = 10.3
            return [receipt]

        self.values["context"] = lambda query: json.loads(_canonical(self.metadata(query)))
        intraday = self.plan["intraday"]
        intraday["focus"] = []
        intraday["refresh"]["limits"].update(event=0, market=0, focus=1)
        self.values["primary"] = primary
        self.assertEqual(self.cycle()["session"]["accepted"], 1)
        rows = {r["entity_id"]: r for r in public_session(self.db, self.clock(), False)["rows"]}
        self.assertEqual(rows[A]["trend_watch"], ["趋势轨道"])
        self.assertFalse(rows[A]["formal"] or rows[A]["focus"] or rows[A].get("sector_watch"))
        self.assertFalse(self.cycle()["session"]["accepted"])
        self.assertEqual([k for k, _ in self.calls].count("primary"), 1)
        rows[A].update(age_ms=30000, price=None)
        rows[C]["focus"] = True
        self.assertEqual(_refresh(list(rows.values()), intraday["refresh"], self.clock())["batches"],
                         [dict(lane="focus", entities=[C])])
        with _read(self.db) as con:
            approval = _priorities(con, self.clock(), self.permit)
        for withdrawal in (approval._replace(holds={A: "block"}), approval._replace(risks={A: ["risk"]})):
            local = rows[A].copy()
            _apply_priorities([local], withdrawal, self.clock())
            self.assertFalse(local.get("priority") or local.get("trend_watch"))
        # The oldest contributing bar expires before the intraday licence.
        expiry = parse_timestamp(ts("10:00:12"))
        self.assertEqual(public_session(self.db, expiry - timedelta(seconds=2), False)["refresh_after_ms"], 2000)
        _apply_priorities([rows[A]], approval, expiry)
        self.assertFalse(rows[A].get("priority") or rows[A].get("trend_watch"))
        self.assertFalse(public_session(self.db, expiry, False)["rows"][0].get("trend_watch"))

    def test_untracked_level_uses_one_existing_focus_slot_per_source_print_across_restarts(self):
        data, self.permit, _ = level_watch_fixture()
        self.samples = data["clock_samples"]
        self.plan = live_profile(self.url, data, self.permit)
        self.plan["intraday"]["signal_policy"] = self.permit["signal_policy"]
        self.plan["routes"].pop("fallback")
        # Simulate a provider repeating exactly the same quote with a later receipt.
        self.values["primary"] = lambda q: _canonical(
            [wire(p) for p in data["observations"] if p["entity_id"] in q["entity_id"]]).encode()
        for at, expected in (("10:00:00", 1), ("10:00:04", 1), ("10:00:05.1", 2),
                             ("10:00:09", 2), ("10:00:12", 2), ("10:00:14", 2)):
            with self.subTest(at=at):
                self.clock = Clock(at)
                self.cycle()
                self.assertEqual([q["entity_id"] for k, q in self.calls if k == "primary"], [[A, B, C], [A]][:expected])
                view = public_session(self.db, self.clock(), False)
                row = view["rows"][0]
                self.assertFalse(view["formal"] or row["formal"] or row["focus"] or row.get("screens"))
                self.assertFalse(view["refresh"]["batches"])
                if at == "10:00:00":
                    self.assertEqual(row["level_watch"]["volume_shares"], 2_000_000)
                if at == "10:00:14":
                    self.assertNotIn("level_watch", row)

    def test_fast_budget_must_be_explicit_and_stay_the_same_after_a_manual_capture(self):
        from tianshu.auto_session import validate_settings
        from tianshu.collection import Reader
        from tianshu.scheduler import _rights
        from tianshu.session_store import ingest_session
        opts = self.plan["intraday"]
        for normal, fast, tick in ((30, True, 1), (30, None, 1), (30, 9, 1), (30, 16, 1),
                                   (30, 10.0, 1), (10, 10, 1), (30, 10, 11)):
            opts["tick_seconds"] = tick
            opts["refresh"].update(focus_seconds=normal, priority_seconds=fast)
            with self.subTest(normal=normal, fast=fast, tick=tick), self.assertRaises(ValueError):
                validate_settings(self.plan)
        opts["tick_seconds"] = 1
        opts["refresh"].update(focus_seconds=30, priority_seconds=15)
        validate_settings(self.plan)
        data, permit, now = seed()
        reader = Reader(self.db, self.plan, self.clock)
        permit.update(_rights(reader, "intraday"))
        data["refresh"] = opts["refresh"].copy()
        ingest_session(self.db, data, permit, now)
        del opts["refresh"]["priority_seconds"]
        self.assertEqual(self.cycle()["session"]["state"], "rejected")
        self.assertFalse(self.calls)

    def test_approved_fast_slot_does_not_rebuy_same_level_or_speed_up_ordinary_focus(self):
        data, self.permit, _ = level_watch_fixture()
        self.samples = data["clock_samples"]
        data["focus"] = [A, B]
        data["refresh"].update(focus_seconds=30, priority_seconds=10)
        data["refresh"]["limits"].update(focus=2, market=0)
        self.plan = live_profile(self.url, data, self.permit)
        self.plan["intraday"]["signal_policy"] = self.permit["signal_policy"]
        self.plan["routes"].pop("fallback")
        self.values["primary"] = lambda q: _canonical(
            [wire(p) for p in data["observations"] if p["entity_id"] in q["entity_id"]]).encode()
        for at, expected in (("10:00:00.200", 1), ("10:00:10", 1), ("10:00:11", 2),
                             ("10:00:12.9", 2), ("10:00:29", 2), ("10:00:30.3", 3), ("10:00:41.1", 4)):
            with self.subTest(at=at):
                self.clock = Clock(at)
                reply = self.cycle()["session"]
                self.assertFalse(reply["formal"])
                self.assertEqual([q["entity_id"] for k, q in self.calls if k == "primary"],
                                 [[A, B], [A], [B], [A]][:expected])
                current = public_session(self.db, self.clock(), False)
                self.assertFalse(current["formal"] or current["refresh"]["batches"])
                self.assertEqual(current["refresh"]["priority_seconds"], 10)
                if at == "10:00:11":
                    self.assertEqual(reply["state"], "partial")
                    self.assertEqual(current["rows"][0]["source_time"], data["observations"][0]["source_time"])

    def test_fixed_sweeps_skip_missed_slots_and_only_fill_gaps_once_across_restarts(self):
        self.plan["intraday"]["focus"] = []
        self.plan["intraday"]["refresh"].update(market_at=["10:00", "10:20", "13:15"], focus_seconds=30)
        for stamp, due in (("09:59:58", False), ("10:00:02", True), ("10:15:02", False),
                           ("10:20:01", True), ("11:14:00", False), ("13:02:00", False),
                           ("13:15:01", True), ("13:36:00", False)):
            with self.subTest(stamp=stamp):
                self.clock = Clock(stamp)
                self.calls.clear()
                self.assertEqual(self.cycle()["session"]["accepted"], 3 if due else 0)
                self.assertEqual([(k, q["entity_id"]) for k, q in self.calls if k != "context"],
                                 [("primary", [A, B, C]), ("fallback", [C])] if due else [])
                view = public_session(self.db, self.clock(), False)
                self.assertEqual(view["refresh"]["batches"], [])
                if due:
                    self.assertEqual([r["price"] for r in view["rows"]], ["105", "105", "102"])

    def test_slow_focus_does_not_extend_expired_quotes_or_delay_a_new_move(self):
        self.plan["routes"]["moves"] = endpoint(self.url+"moves", "unit-quote", "unit-origin")
        self.plan["intraday"]["refresh"].update(market_at=["10:20", "13:15"], focus_seconds=60)
        self.values["moves"] = []
        def short(query):
            answer = self.primary(query)
            for tick in answer:
                tick["payload"]["valid_until"] = ts("10:00:11")
            return answer
        self.values["primary"] = short
        self.assertEqual(self.cycle()["session"]["accepted"], 1)
        self.clock = Clock("10:00:20")
        self.assertEqual(self.cycle()["session"]["accepted"], 0)
        row = public_session(self.db, self.clock(), False)["rows"][1]
        self.assertEqual((row["status"], row["price"], row["fresh"]), ("过期", None, False))
        self.values["primary"] = self.primary
        move = wire(packet(A, "10:00:23", "move", "合成异动"))
        move["source"] = "unit-quote"
        move["payload"]["upstream"] = "unit-origin"
        self.values["moves"] = [move]
        self.clock = Clock("10:00:24")
        self.assertEqual(self.cycle()["session"]["accepted"], 2)
        self.clock = Clock("10:01:03")
        self.assertEqual(self.cycle()["session"]["accepted"], 1)
        self.assertEqual([q["entity_id"] for k, q in self.calls if k=="primary"], [[B], [A], [B]])

    def test_expiry_and_database_rollback_do_not_spend_the_same_sweep_twice(self):
        from shutil import copyfile
        from tianshu.archive import backup
        self.plan["intraday"]["focus"] = []
        self.plan["intraday"]["refresh"]["market_at"] = ["10:00", "13:15"]
        self.clock = Clock("09:59:50")
        self.cycle()
        saved = self.db.with_suffix(".before")
        backup(self.db, saved)
        self.clock = Clock("10:00:02")
        def short(query):
            reply = [self.quote(e, 105) for e in query["entity_id"]]
            for tick in reply:
                tick["payload"]["valid_until"] = ts("10:00:11")
            return reply
        self.values["primary"] = short
        self.assertEqual(self.cycle()["session"]["accepted"], 3)
        self.clock = Clock("10:00:15")
        self.assertEqual(self.cycle()["session"]["accepted"], 0)
        self.assertEqual([r["status"] for r in public_session(self.db, self.clock(), False)["rows"]], ["过期"] * 3)
        copyfile(saved, self.db)
        self.clock = Clock("10:00:20")
        self.assertEqual(self.cycle()["session"]["accepted"], 0)
        self.assertEqual([k for k, _ in self.calls if k != "context"], ["primary"])
        self.assertEqual([r["status"] for r in public_session(self.db, self.clock(), False)["rows"]], ["缺失"] * 3)

    def test_crossing_a_sweep_during_journal_write_defers_without_spending_quota(self):
        from tianshu.collection import Reader
        self.plan["intraday"]["focus"] = []
        self.plan["intraday"]["refresh"]["market_at"] = ["10:00", "10:01"]
        self.clock = Clock("10:00:59")
        save = Reader.save
        def delay(reader):
            if reader.state["budgets"].get("unit-origin", {}).get("count") == 1:
                self.clock.time += timedelta(seconds=1)
            save(reader)
        with patch.object(Reader, "save", delay):
            self.assertEqual(self.cycle()["session"]["state"], "waiting")
        self.assertEqual([k for k, _ in self.calls], ["context"])
        self.assertEqual(Reader(self.db, self.plan, self.clock).state["budgets"]["unit-origin"]["count"], 0)
        self.clock = Clock("10:01:04")
        self.assertEqual(self.cycle()["session"]["accepted"], 3)
        self.assertEqual([k for k, _ in self.calls], ["context", "primary", "fallback"])

    def test_a_previous_sweep_cannot_mask_gaps_in_the_new_one(self):
        self.plan["intraday"]["focus"] = []
        self.plan["intraday"]["refresh"]["market_at"] = ["10:00", "10:02"]
        self.assertEqual(self.cycle()["session"]["accepted"], 3)
        self.clock = Clock("10:02:01")
        self.values["primary"] = []
        self.assertEqual(self.cycle()["session"]["accepted"], 3)
        self.assertEqual([q["entity_id"] for k, q in self.calls if k=="fallback"], [[C], [A, B, C]])

    def test_slow_checks_wake_for_the_last_sweep_before_lunch(self):
        opts = self.plan["intraday"]
        opts.update(focus=[], tick_seconds=120)
        opts["refresh"].update(focus_seconds=120, market_at=["11:29", "14:56"])
        self.clock = Clock("11:28:30")
        stop = Event()
        calls = []
        def advance(seconds):
            self.clock.time += timedelta(seconds=seconds)
            if self.clock.time >= Clock("11:30:00").time:
                stop.set()
        def prices(query):
            calls.append(self.clock.time.strftime("%H:%M:%S"))
            return self.primary(query)
        self.values["primary"] = prices
        with patch.object(stop, "wait", advance):
            run(self.db, self.plan, stop=stop, clock=self.clock)
        self.assertEqual(calls, ["11:29:00"])

    def test_stale_on_arrival_can_fill_after_a_wait_but_no_second_primary(self):
        self.plan["intraday"]["focus"] = []
        self.plan["intraday"]["refresh"]["market_at"] = ["10:00", "10:15"]
        self.plan["routes"]["fallback"]["min_interval_ms"] = 916000
        self.assertEqual(self.cycle()["session"]["accepted"], 3)
        self.values["primary"] = [self.quote(e, 105, stamp="10:01:01") for e in (A, B, C)]
        self.clock = Clock("10:15:02")
        self.assertEqual(self.cycle()["session"]["state"], "waiting")
        self.clock = Clock("10:15:20")
        self.assertEqual(self.cycle()["session"]["accepted"], 3)
        self.assertEqual([k for k, _ in self.calls if k != "context"],
                         ["primary", "fallback", "primary", "fallback"])

    def test_no_ambiguous_or_out_of_phase_sweep_times(self):
        from tianshu.auto_session import validate_settings
        budget = self.plan["intraday"]["refresh"]
        for slots in (None, "10:20", ["10:20"], ["09:15", "13:15"], ["10:20", "14:57"],
                      ["10:20", "11:30"], ["13:15", "10:20"], ["10:20", "10:20"],
                      ["9:30", "13:15"], ["09:30", "10:00", "13:00", "14:00"]):
            budget.update(market_at=slots)
            with self.subTest(slots=slots), self.assertRaises(ValueError):
                validate_settings(self.plan)
        budget.update(market_at=["10:00", "13:30"], market_minutes=30)
        with self.assertRaises(ValueError):
            validate_settings(self.plan)

    def test_pre_move_quote_is_not_confirmation_after_primary_returns_empty(self):
        self.plan["routes"]["moves"] = endpoint(self.url+"moves", "unit-quote", "unit-origin")
        self.plan["intraday"]["refresh"].update(market_at=["10:00", "13:15"], focus_seconds=60)
        self.values["moves"] = []
        self.assertEqual(self.cycle()["session"]["accepted"], 3)
        self.calls.clear()
        self.clock = Clock("10:00:05")
        move = wire(packet(B, "10:00:03", "move", "合成异动"))
        move["source"], move["payload"]["upstream"] = "unit-quote", "unit-origin"
        self.values.update(moves=[move], primary=[])
        self.assertEqual(self.cycle()["session"]["accepted"], 2)
        self.assertEqual([(k, q["entity_id"]) for k, q in self.calls if k != "moves"],
                         [("primary", [B]), ("fallback", [B])])
        row = public_session(self.db, self.clock(), False)["rows"][1]
        self.assertEqual((row["source"], row["price"]), ("unit-fill", "102"))

    def test_lagging_fill_does_not_requeue_the_same_move_or_suppress_a_new_one(self):
        self.plan["routes"]["moves"] = endpoint(self.url+"moves", "unit-quote", "unit-origin")
        self.plan["intraday"]["refresh"].update(market_at=["10:20", "13:15"], focus_seconds=60)
        self.plan["intraday"]["focus"] = []
        self.values["primary"] = []
        for moment, event, price_at, count in (("10:00:05", "10:00:04", "10:00:03", 1),
                                                ("10:00:06", "10:00:04", "10:00:03", 1),
                                                ("10:00:08", "10:00:07", "10:00:08", 2)):
            self.clock = Clock(moment)
            move = wire(packet(B, event, "move", "合成异动"))
            move["source"], move["payload"]["upstream"] = "unit-quote", "unit-origin"
            self.values.update(moves=[move], fallback=[self.quote(B, 102, True, stamp=price_at)])
            self.cycle()
            self.assertEqual([k for k, _ in self.calls].count("fallback"), count)
            row = public_session(self.db, self.clock(), False)["rows"][1]
            self.assertEqual(parse_timestamp(row["source_time"]), parse_timestamp(ts(price_at)))

    def test_wake_without_an_initial_file_priority_merge_only_missing_and_lunch(self):
        self.plan["routes"]["moves"] = endpoint(self.url+"moves", "unit-quote", "unit-origin")
        self.clock = Clock("09:05:00")
        self.assertEqual(self.cycle()["session"]["state"], "prepared")
        self.assertEqual([k for k,_ in self.calls], ["context"])
        self.clock = Clock("10:00:02")
        move = wire(packet(A, "10:00:01", "move", "合成异动"))
        move["source"] = "unit-quote"
        move["payload"]["upstream"] = "unit-origin"
        self.values["moves"] = [move]
        first = self.cycle()["session"]
        self.assertEqual((first["accepted"], first["formal"]), (4, False))
        self.assertEqual([(k,q.get("entity_id")) for k,q in self.calls[1:]],
                         [("context", None), ("moves", None), ("primary", [A]),
                          ("primary", [B]), ("primary", [C]), ("fallback", [C])])
        view = public_session(self.db, self.clock(), False)
        self.assertEqual([r["price"] for r in view["rows"]], ["105", "105", "102"])
        self.assertEqual([r["pct"] for r in view["rows"]], ["+5.00", "+5.00", "+2.00"])
        self.assertFalse(any(r["timely"] for r in view["rows"]))
        self.assertGreater(parse_timestamp(view["rows"][0]["received_time"]), datetime.fromisoformat(ts("10:00:02")))
        self.calls.clear()
        self.assertEqual(self.cycle()["session"]["accepted"], 0)
        self.assertEqual([k for k,_ in self.calls], ["moves"])
        self.clock.time += timedelta(seconds=8)
        self.cycle()
        self.assertEqual([q["entity_id"] for k,q in self.calls if k=="primary"], [[A, B]])
        # Active moves retain priority without manufacturing a focus_in event.
        self.assertFalse(public_session(self.db, self.clock(), False)["rows"][0]["focus"])
        self.calls.clear()
        self.clock = Clock("12:01:00")
        self.assertEqual(self.cycle(), {"state":"pause"})
        self.assertFalse(self.calls)
        self.clock = Clock("13:00:04")
        self.values["moves"] = []
        self.assertEqual(self.cycle()["session"]["accepted"], 3)
        self.assertEqual(self.calls[0][1]["phase"], ["下午连续竞价"])

    def test_shared_event_budget_resumes_with_quotes_instead_of_consuming_every_slot(self):
        routes = self.plan["routes"]
        routes["primary"].update(min_interval_ms=500)
        routes["moves"] = dict(routes["primary"], url=self.url+"moves")
        self.values["moves"] = []
        self.plan["intraday"]["focus"] = []
        self.plan["intraday"]["refresh"].update(batch_size=3)
        job = self.cycle()["session"]
        self.assertEqual(job["state"], "waiting")
        self.assertEqual([k for k, _ in self.calls], ["context", "moves"])
        self.clock.time = parse_timestamp(job["next"]).astimezone(self.clock.time.tzinfo)
        self.assertEqual(self.cycle()["session"]["accepted"], 3)
        self.assertEqual([k for k, _ in self.calls], ["context", "moves", "primary", "fallback"])
        self.assertEqual(self.calls[-1][1]["entity_id"], [C])
        self.clock.time += timedelta(seconds=1)
        self.cycle()
        self.assertEqual([k for k, _ in self.calls[4:]], ["moves"])

    def test_opening_match_collected_then_separately_published_screen(self):
        data, self.permit, self.clock, _, screen = opening_source(self.db)
        self.plan = live_profile(self.url, data, self.permit)
        self.plan["intraday"]["refresh"].update(batch_size=2, limits=dict(market=2, focus=2, event=1))
        self.plan["routes"]["moves"] = endpoint(self.url+"moves", "unit-quote", "unit-origin")
        self.samples = data["clock_samples"]
        self.values["moves"] = []
        self.values["primary"] = _canonical([wire(p) for p in data["observations"]]).encode()
        self.clock = Clock("09:25:54")
        self.assertEqual(self.cycle()["session"]["accepted"], 2)
        self.values["moves"] = _canonical([wire(screen)]).encode()
        self.clock = Clock("09:26:01")
        result = self.cycle()["session"]
        self.assertEqual((result["screens"], result["formal"]), (1, False))
        view = public_session(self.db, self.clock(), False)
        self.assertEqual(sum(1 for k,q in self.calls if k=="primary"), 1)
        self.assertEqual(view["screens"][0]["count"], 1)
        self.assertFalse(view["rows"][0]["screens"][0]["formal"])

    def test_news_wake_does_not_repeat_quote_requests_or_delay_next_check(self):
        from tests.test_auto_events import Subscription
        sub = Subscription()
        self.plan["intraday"]["tick_seconds"] = 5
        self.plan["events"] = sub.plan["events"] | dict(interval_seconds=1)
        self.plan["sources"] = sorted(set(self.plan["sources"] + sub.plan["sources"]))
        self.plan["routes"].update(events=endpoint(self.url+"events", "unit-notices", "unit-origin"),
                                   moves=endpoint(self.url+"moves", "unit-quote", "unit-origin"))
        # Even without an earlier decision the monitor will recheck its scope.
        polls, stop, start = [], Event(), self.clock.time
        self.values["moves"] = lambda query: polls.append(self.clock.time) or []

        def advance(seconds):
            self.clock.time += timedelta(seconds=seconds)
            if self.clock.time >= start + timedelta(seconds=5.5):
                stop.set()

        with patch.object(stop, "wait", advance):
            run(self.db, self.plan, stop=stop, clock=self.clock)
        self.assertEqual(len(polls), 2)
        self.assertAlmostEqual((polls[1]-polls[0]).total_seconds(), 5, places=2)
        self.assertNotIn("events", [k for k, _ in self.calls])

    def test_primary_throttle_still_serves_missing_market_and_focus_from_backup(self):
        self.values["primary"] = ("17", 429)
        first = self.cycle()["session"]
        self.assertEqual((first["state"], first["accepted"]), ("partial", 3))
        self.assertEqual([(k, q.get("entity_id")) for k, q in self.calls],
                         [("context", None), ("primary", [B]), ("fallback", [B]), ("fallback", [A, C])])
        self.calls.clear()
        self.clock.time += timedelta(seconds=9)
        again = self.cycle()["session"]
        self.assertEqual((again["state"], again["accepted"]), ("partial", 1))
        self.assertEqual([(k, q["entity_id"]) for k, q in self.calls], [("fallback", [B])])
        self.calls.clear()
        self.values["primary"] = self.primary
        self.clock.time += timedelta(seconds=9)
        recovered = self.cycle()["session"]
        self.assertEqual(recovered["accepted"], 1)
        self.assertEqual([(k, q["entity_id"]) for k, q in self.calls], [("primary", [B])])

    def test_worker_distinguishes_backoff_from_normal_idle_after_recovery(self):
        del self.plan["routes"]["fallback"]
        self.plan["intraday"]["trip_after"] = 1
        self.values["primary"] = 429
        self.assertEqual(self.cycle()["session"]["state"], "partial")
        self.calls.clear()
        waiting = self.cycle()["session"]
        self.assertEqual((waiting["state"], waiting["waiting"], self.calls), ("partial", 3, []))
        self.clock.time += timedelta(seconds=3)
        self.values["primary"] = lambda q: [self.quote(e, 101) for e in q["entity_id"]]
        self.assertEqual(self.cycle()["session"]["accepted"], 3)
        self.calls.clear()
        idle = self.cycle()["session"]
        self.assertEqual((idle["state"], idle["waiting"], self.calls), ("observed", 0, []))

    def test_session_ends_between_quota_reservation_and_network(self):
        from tianshu.collection import Reader
        save = Reader.save

        def delayed(reader):
            save(reader)
            self.clock.time += timedelta(seconds=2)

        for start in ("11:29:59", "14:59:59"):
            self.clock = Clock(start)
            with patch.object(Reader, "save", delayed):
                self.assertEqual(self.cycle()["session"]["state"], "rejected")
        self.assertFalse(self.calls)

    def test_intraday_only_loop_crosses_lunch_and_never_calls_daily(self):
        del self.plan["daily_at"], self.plan["routes"]["daily"], self.plan["routes"]["reference"]
        self.clock = Clock("11:30:03")
        seen, stop = [], Event()

        def report(item):
            seen.append(item)
            if "session" in item:
                stop.set()

        def advance(seconds):
            self.assertGreater(seconds, 5000)
            self.clock.time += timedelta(seconds=seconds)

        with patch.object(stop, "wait", advance):
            run(self.db, self.plan, clock=self.clock, stop=stop, report=report)
        self.assertEqual(seen[0], {"state": "pause"})
        self.assertEqual(seen[1]["session"]["phase"], "下午连续竞价")
        self.calls.clear()
        self.clock = Clock("15:20:00")
        self.assertEqual(self.cycle(), {"state":"finished"})
        self.assertFalse(self.calls)

    def test_not_a_quote_source_without_intraday_rights_or_phase_confirmation(self):
        self.values["context"] = {"calendar": self.permit["calendar"] | {"is_open":False}}
        self.assertEqual(self.cycle()["session"]["state"], "closed")
        self.assertEqual(len(self.calls), 1)
        self.assertFalse(self.db.exists())

    def test_incremental_trigger_uses_local_policy_and_actual_received_ticks(self):
        from tests.test_session_selection import history
        from tests.test_session_signals import simultaneous, pending
        history(self.db)
        data, self.permit, _, other_screen = simultaneous()
        # No focus interval is due. Receiving the scan must not refetch either price.
        data["focus"] = []
        self.plan = live_profile(self.url, data, self.permit)
        self.plan["intraday"]["signal_policy"] = self.permit["signal_policy"]
        self.plan["intraday"]["refresh"].update(batch_size=2, limits=dict(market=2, focus=2, event=1))
        self.plan["routes"]["moves"] = endpoint(self.url+"moves", "unit-quote", "unit-origin")
        self.samples = data["clock_samples"]
        first, other, move = [wire(x) for x in data["observations"]]
        quotes = {A: first, B: other}
        self.values["primary"] = lambda q: _canonical([quotes[k] for k in q["entity_id"]]).encode()
        self.values["moves"] = [move]
        self.clock = Clock("09:59:57")
        self.assertFalse(self.cycle()["session"]["formal"])
        self.assertEqual(pending(self.db, self.clock()), [])
        screens = [wire(x["screen"]) for x in (data, other_screen)]
        for screen in screens:
            screen["payload"].pop("known_at")
            for q in screen["payload"]["quotes"]["items"]:
                q.pop("observation_id")
                q.pop("received_time")
        self.values["moves"] = _canonical([*screens, screens[0]]).encode()
        self.clock = Clock("10:00:01")
        accepted = self.cycle()["session"]
        self.assertTrue(accepted["formal"], accepted)
        self.assertEqual(accepted["screens"], 2)
        view = public_session(self.db, self.clock(), False)
        row = view["rows"][0]
        self.assertTrue(row["formal"])
        self.assertEqual(len(row["screens"]), 2)
        self.assertEqual(len({r["signal_id"] for r in row["screens"]}), 1)
        only, = pending(self.db, self.clock())
        self.assertEqual(row["intraday_signals"][0]["signal_id"], only["signal_id"])
        self.assertEqual(only["state"], "待审核")
        received = [k for name, query in self.calls if name == "primary" for k in query["entity_id"]]
        self.assertCountEqual(received, [A, B])

    def test_continuous_worker_checks_bytes_on_every_resume_and_keeps_old_archive_format(self):
        from contextlib import closing
        from decimal import Decimal
        from hashlib import sha256
        import json
        import sqlite3
        from tianshu.session_receipt import _decode

        results, counts, stop = [], [], Event()
        self.plan["intraday"]["focus"] = [B]
        self.plan["intraday"]["refresh"]["focus_seconds"] = 5

        def advance(seconds):
            self.clock.time += timedelta(seconds=max(6, seconds))
            counts.append(len(self.calls))
            if len(counts) == 2:
                with closing(sqlite3.connect(self.db)) as con:
                    rows = con.execute("SELECT digest,frozen FROM captures ORDER BY rowid").fetchall()
                    for digest, frozen in rows:
                        self.assertEqual(sha256(frozen.encode()).hexdigest(), digest)
                        self.assertEqual(_canonical(json.loads(frozen, parse_float=Decimal)), frozen)
                    self.assertGreater(len(rows), 2)
                    con.execute("UPDATE captures SET frozen=frozen||' ' WHERE rowid=(SELECT max(rowid) FROM captures)")
                    con.commit()
            if len(counts) == 3:
                stop.set()

        with patch.object(stop, "wait", advance), patch("tianshu.session_receipt._decode", wraps=_decode) as decode:
            run(self.db, self.plan, clock=self.clock, stop=stop, report=results.append)
        self.assertEqual(decode.call_count, 1)
        self.assertEqual(results[-1]["session"]["state"], "rejected")
        self.assertGreater(counts[1], counts[0])
        self.assertEqual(counts[2], counts[1])

    def test_backup_rate_limit_must_not_freeze_the_primary_or_other_market_groups(self):
        self.plan["intraday"].update(trip_after=8, base_seconds=1)
        self.values["primary"] = lambda q: 502 if B in q["entity_id"] else [
            self.quote(k, 102) for k in q["entity_id"]]
        self.values["fallback"] = ("120", 429)
        self.assertEqual(self.cycle()["session"]["accepted"], 2)
        self.clock.time += timedelta(seconds=5)
        self.assertEqual(self.cycle()["session"]["state"], "partial")
        self.clock.time += timedelta(seconds=8)
        self.values["primary"] = self.primary
        self.assertEqual(self.cycle()["session"]["accepted"], 1)
        self.assertEqual([q["entity_id"] for k, q in self.calls if k == "fallback"], [[B]])
        view = public_session(self.db, self.clock(), False)
        self.assertEqual([r["price"] for r in view["rows"]], ["102", "105", "102"])
