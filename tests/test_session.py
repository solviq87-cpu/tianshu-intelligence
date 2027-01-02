"""Fictitious local observations, no data rights or external requests."""

from copy import deepcopy
from datetime import datetime, timedelta
import json
import unittest
from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from tianshu.archive import backup
from tianshu.session_store import ingest_session, public_session, session_for_run

from tianshu.session import _refresh, analyze_session, market_phase


A, B, C = "SH:stock:609999", "SZ:stock:009997", "SZ:stock:009998"
DAY = "2026-07-07"
BATCH = "isolated-session"


def ts(clock):
    return DAY + "T" + clock + "+08:00"


def packet(entity, clock, kind, value, *, receipt=None, end="15:10:00", board=None):
    stamp = ts(clock)
    p = dict(kind=kind, entity_id=entity, phase=market_phase(datetime.fromisoformat(stamp)),
             trade_date=DAY, batch_id=BATCH, evidence_ref="private-index", upstream="synthetic-origin",
             valid_until=ts(end))
    if kind in ("move", "focus_in", "focus_out"):
        p.update(reason=value)
    else:
        p.update(price_cny_unadjusted=value, reference_close_cny=100)
    if board is not None:
        p["board"] = board
    return dict(schema_version=0, entity_id=entity, quality="available", source="synthetic-quote",
                source_time=stamp, received_time=ts(receipt or clock), payload=p)


def session_fixture(clock="10:00:00"):
    """A synthetic reference shape for the private session entry point."""
    now = datetime.fromisoformat(ts(clock))
    scope = dict(mode="synthetic", trade_date=DAY, batch_id=BATCH)
    common = dict(source="synthetic-book", known_at=ts("09:00:00"), trade_date=DAY)
    calendar = dict(common, is_open=True, ordinary_session=True, rules_version="example-1",
                    phase=market_phase(now), session_close=ts("15:00:00"))
    stocks = {e: dict(name=name, sector="合成板块", tradable=True, trade_status="active",
                      is_st=False, reference_close_cny=100, limit_up_cny=110, limit_down_cny=90)
              for e, name in zip((A, B, C), ("合成甲", "合成乙", "合成丙"))}
    permit = dict(scope, calendar=calendar, master=dict(common, securities=stocks),
                  sources=["synthetic-book", "synthetic-origin", "synthetic-quote"],
                  evidence_ref="private-permit", valid_until=ts("20:00:00"),
                  local_analysis_and_archive=False)
    observations = [
        packet(A, "09:19:59", "indicative", 103),
        packet(A, "09:24:58", "indicative", 102),
        packet(A, "09:25:00", "matched", 99),
        packet(A, "09:35:00", "focus_in", "合成重点跟踪"),
        packet(A, "09:59:50", "trade", 109, receipt="09:59:51"),
        packet(A, "09:59:58", "move", "合成异动原件"),
        packet(B, "09:59:39", "trade", 102),
    ]
    snapshot = dict(scope, as_of=ts(clock), focus=[B], suspected=[C],
                    observations=[p for p in observations if p["received_time"] <= ts(clock)],
                    refresh=dict(batch_size=1, limits=dict(event=1, focus=1, market=1), focus_seconds=8))
    return snapshot, permit, now


def live_batch(key, clock, *ticks):
    data, permit, now = session_fixture(clock)
    data["observations"] = list(ticks)
    data["mode"] = permit["mode"] = "intraday"
    permit["local_analysis_and_archive"] = True
    data, permit = json.loads(json.dumps([data, permit]).replace("synthetic-", "unit-").replace(BATCH, key))
    return data, permit, now


def level_watch_fixture():
    """Fictional Sina-format wire rows and a previously authorised price/volume level."""
    from tests.test_quote_rows import text_row
    from tests.test_session_proof import proof_fixture
    from tianshu.quote_rows import packets
    data, permit, now = proof_fixture()
    raw = b"\n".join(text_row(e, sina=True, patch={0: s["name"], 8: "2000000", 9: "204000000"})
                     for e, s in permit["master"]["securities"].items())
    prints = packets("sina-quote", raw, [A, B, C], DAY, BATCH, "unit-quote", "unit-origin", now, 60)
    data.update(observations=prints, focus=[], suspected=[], refresh=dict(
        limits=dict(event=1, focus=1, market=3), batch_size=3, focus_seconds=5, market_at=["10:00", "13:15"]))
    point = dict(price_cny=102, volume_shares=2_000_000, invalid_below_cny=100)
    permit["signal_policy"] = dict(trade_date=DAY, batch_id=BATCH, source="unit-book", version="original-1",
                                   known_at=ts("09:00:00"), valid_until=ts("11:30:00"),
                                   evidence_ref="private-approved-level", levels={"momentum": {A: point}})
    return data, permit, now


def _incomplete_preseal(data, grant, *, veto):
    from tests.test_session_signals import preseal_frame
    screen = preseal_frame()[0]["screen"]
    p = screen["payload"]
    p.update(universe_count=3, observed_count=3, quotes=None)
    if veto:
        risk = p["confirmation"]
        risk["securities"][A].update(sector=grant["master"]["securities"][A]["sector"],
                                    source_time=data["observations"][0]["source_time"])
        risk["market_risk"]["blocked"] = True
    else:
        del p["confirmation"]
    return screen


class SessionTests(unittest.TestCase):
    def test_priority_interval_is_per_stock_per_print_not_a_signal_or_new_focus_slot(self):
        from tianshu.session_store import _apply_priorities
        for origin in ("spare", "focus", "personal", "sector"):
            with self.subTest(origin=origin):
                data, permit, now = level_watch_fixture()
                data["focus"] = [A, B] if origin == "focus" else [B]
                policy = data["refresh"]
                policy.update(focus_seconds=30, priority_seconds=10)
                policy.pop("market_at")
                data["as_of"] = ts("10:00:00.200")
                data["observations"][0]["received_time"] = data["as_of"]
                tracked = {A} if origin == "personal" else set()
                sectors = {A} if origin == "sector" else set()
                for ms, due in ((10000, False), (10200, True), (12000, True), (13000, False)):
                    at = now + timedelta(milliseconds=ms)
                    view = analyze_session(data, permit, at)
                    rows = view["rows"]
                    _apply_priorities(rows, (tracked, sectors, {}, {}, now + timedelta(minutes=1)), at)
                    plan = _refresh(rows, policy, at)
                    self.assertEqual(plan["batches"], [dict(lane="focus", entities=[A])] if due else [])
                    self.assertFalse(view["formal"] or any(r["formal"] for r in rows))
                    spent = dict(level_checks={A: rows[0]["source_time"]})
                    self.assertFalse(_refresh(rows, policy, at, progress=spent)["batches"])
                    if due:
                        _apply_priorities(rows, (tracked, sectors, {A: ["risk"]}, {}, None), at)
                        self.assertFalse(_refresh(rows, policy, at)["batches"])

    def test_priority_auction_move_and_normal_focus_share_the_same_budget(self):
        for phase, kind in (("09:17", "indicative"), ("09:21", "indicative"), ("14:58", "indicative"),
                            ("09:25", "matched"), ("10:00", "trade")):
            with self.subTest(phase=phase):
                data, permit, now = live_batch(BATCH, phase+":02", *(
                    packet(key, phase+":00", kind, 101, receipt=phase+":02") for key in (A, B, C)))
                data["focus"] = [A, B]
                data["refresh"].update(focus_seconds=30, priority_seconds=10, batch_size=3,
                                       limits=dict(event=1, focus=2, market=0))
                if kind == "trade":
                    move = packet(A, phase+":00", "move", "合成异动", end=phase+":14")
                    move["source"], move["payload"]["upstream"] = "unit-quote", "unit-origin"
                    data["observations"].append(move)
                def batches(seconds):
                    view = analyze_session(data, permit, now + timedelta(seconds=seconds))
                    self.assertFalse(view["formal"] or any(r["formal"] for r in view["rows"]))
                    return view["refresh"]["batches"]
                self.assertFalse(batches(9))
                eligible = [A, B] if kind == "indicative" else [A] if kind == "trade" else []
                self.assertEqual(batches(10), [dict(lane="focus", entities=eligible)] if eligible else [])
                if kind == "trade":
                    self.assertFalse(batches(12))
                self.assertEqual(batches(30), [dict(lane="focus", entities=[A, B])])

    def test_observed_levels_are_one_expiring_request_for_evidence_only(self):
        data, permit, now = level_watch_fixture()
        levels = permit["signal_policy"]["levels"]
        levels["preseal"] = deepcopy(levels["momentum"])
        early = analyze_session(data, permit, now + timedelta(seconds=4))
        self.assertEqual(early["refresh"]["batches"], [])
        instant = now + timedelta(seconds=5)
        view = analyze_session(data, permit, instant)
        a, b, c = view["rows"]
        self.assertEqual([l["kind"] for l in a["level_watch"]["levels"]], ["momentum", "preseal"])
        self.assertEqual(view["refresh"]["batches"], [dict(lane="focus", entities=[A])])
        self.assertEqual([r["entity_id"] for r in view["rows"] if r.get("level_watch")], [A])
        self.assertFalse(a["focus"] or a["events"] or a.get("screens") or a["formal"] or view["formal"])
        self.assertNotIn("screen", data)
        end = datetime.fromisoformat(a["level_watch"]["expires_at"])
        self.assertEqual(end, now + timedelta(seconds=12, microseconds=998501))
        self.assertTrue(_refresh(view["rows"], data["refresh"], end - timedelta(microseconds=1))["batches"])
        self.assertFalse(_refresh(view["rows"], data["refresh"], end)["batches"])
        self.assertNotIn("level_watch", analyze_session(data, permit, end)["rows"][0])
        for role in ("focus", "priority"):
            with self.subTest(role=role):
                b[role] = True
                plan = _refresh(view["rows"], data["refresh"], instant)
                self.assertEqual(plan["batches"], [dict(lane="focus", entities=[B])])
                self.assertEqual(plan["waiting"], [A])
                b[role] = False
        c["events"] = [dict(kind="move", active=True, source_time=ts("09:59:59"))]
        self.assertEqual(_refresh(view["rows"], data["refresh"], instant)["batches"],
                         [dict(lane="event", entities=[C]), dict(lane="focus", entities=[A])])

    def test_incomplete_preseal_does_not_cancel_an_independent_momentum_level(self):
        from tests.test_refresh import Clock, controls
        from tianshu.refresh import refresh_source

        for case in ("unrelated", "same_rule", "risk", "expired", "no_budget"):
            with self.subTest(case=case), TemporaryDirectory() as tmp:
                db = Path(tmp) / "quotes"
                data, grant, now = level_watch_fixture()
                screen = _incomplete_preseal(data, grant, veto=case == "risk")
                policy = grant["signal_policy"]
                if case == "same_rule":
                    policy["levels"]["preseal"] = policy["levels"].pop("momentum")
                elif case == "expired":
                    policy["valid_until"] = ts("10:00:05")
                elif case == "no_budget":
                    data["refresh"]["limits"]["focus"] = 0
                ingest_session(db, data, grant, now)
                routes = controls()
                routes.pop("fallback")
                calls, sweep = [], {}

                def fetch(route, keys):
                    calls.append((route, keys))
                    return [dict(q, received_time=clock().isoformat())
                            for q in data["observations"] if q["entity_id"] in keys]

                clock = Clock("10:00:00.1")
                stats = refresh_source(db, routes, fetch, clock=clock, events=[screen], _sweep=sweep)
                self.assertEqual((stats["screens"], stats["rejected"], calls), (1, 0, []))
                view = public_session(db, now + timedelta(seconds=5), False)
                self.assertIsNone(view["screens"][0]["count"])
                self.assertEqual(bool(view["rows"][0].get("level_watch")), case == "unrelated")
                expected = [{"lane": "focus", "entities": [A]}] if case == "unrelated" else []
                self.assertEqual(view["refresh"]["batches"], expected)
                # Replaying the same source print, even after another interval,
                # must not cost another focus slot or produce a signal.
                for at in ("10:00:05.2", "10:00:10.5"):
                    clock = Clock(at)
                    stats = refresh_source(db, routes, fetch, clock=clock, _sweep=sweep)
                    self.assertFalse(stats["formal"])
                    self.assertEqual(calls, [("primary", [A])] if expected else [])

    def test_unranked_risk_removes_the_followup_from_manual_capture_projection(self):
        # No auto-refresh journal exists to trigger a second queue projection.
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "quotes"
            data, grant, now = level_watch_fixture()
            data["screen"] = _incomplete_preseal(data, grant, veto=True)
            ingest_session(db, data, grant, now)
            view = public_session(db, now + timedelta(seconds=5), False)
            row = view["rows"][0]
            self.assertIn("市场硬风险", row["risk_stop"]["reasons"])
            self.assertNotIn("level_watch", row)
            self.assertEqual(view["refresh"]["batches"], [])
            self.assertFalse(view["formal"])

    def test_level_discovery_uses_only_exact_same_stock_evidence_and_approved_budget(self):
        for case in ("price", "volume", "low_cash", "lot", "rounded_cash", "bare", "older", "warning", "conflict",
                     "no_limit", "no_clock", "no_roster", "late_policy", "expired", "opening", "no_budget"):
            with self.subTest(case=case):
                data, permit, now = level_watch_fixture()
                stock = permit["master"]["securities"][A]
                policy = permit["signal_policy"]
                point = policy["levels"]["momentum"][A]
                tick = data["observations"][0]
                detail = tick["payload"]["trade_detail"]
                if case == "price":
                    point["price_cny"] = 103
                elif case == "volume":
                    point["volume_shares"] += 1
                elif case == "low_cash":
                    point.update(volume_shares=30_000)
                    detail.update(volume=30_000, amount=3_060_000)
                elif case == "lot":
                    point.update(volume_shares=20_000)
                    detail.update(volume=20_000, volume_unit="lot")
                elif case == "rounded_cash":
                    detail.update(amount=20_400, amount_unit="wan_cny")
                elif case == "bare":
                    tick["payload"].pop("trade_detail")
                elif case in ("older", "conflict"):
                    extra = deepcopy(tick)
                    if case == "older":
                        extra["source_time"] = ts("09:59:59")
                        extra["payload"].pop("trade_detail")
                    else:
                        extra["payload"]["price_cny_unadjusted"] = 103
                    data["observations"].append(extra)
                elif case == "warning":
                    stock["is_st"] = True
                elif case == "no_limit":
                    stock.pop("limit_down_cny")
                elif case == "no_clock":
                    data.pop("clock_samples")
                elif case == "no_roster":
                    permit.pop("market_roster")
                elif case == "late_policy":
                    policy["known_at"] = ts("09:59:59")
                elif case == "expired":
                    policy["valid_until"] = ts("10:00:04")
                elif case == "opening":
                    policy["levels"]["opening"] = policy["levels"].pop("momentum")
                else:
                    data["refresh"]["limits"]["focus"] = 0
                view = analyze_session(data, permit, now + timedelta(seconds=5))
                self.assertFalse(any(r.get("level_watch") for r in view["rows"]))
                self.assertFalse(any(b["lane"] == "focus" for b in view["refresh"]["batches"]))
                self.assertFalse(view["formal"])

    def test_level_cannot_borrow_volume_from_the_previous_batch_or_advance_the_focus_clock(self):
        from decimal import Decimal
        from tianshu.pipeline import _canonical
        data, permit, now = level_watch_fixture()
        data["refresh"].pop("market_at")
        data["refresh"]["focus_seconds"] = 8
        # A two-second source lag doesn't move the first follow-up two seconds earlier.
        for seconds in (6, 7, 8):
            plan = analyze_session(data, permit, now + timedelta(seconds=seconds))["refresh"]
            self.assertEqual(bool(plan["batches"]), seconds == 8)
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "quotes"
            ingest_session(db, data, permit, now)
            self.assertIn("level_watch", public_session(db, now, False)["rows"][0])
            data, permit = json.loads(_canonical([data, permit]).replace(BATCH, "second-batch"), parse_float=Decimal)
            data["observations"][0]["payload"].pop("trade_detail")
            data["as_of"] = ts("10:00:01")
            ingest_session(db, data, permit, now + timedelta(seconds=1))
            view = public_session(db, now + timedelta(seconds=8), False)
            self.assertTrue(view["rows"][0]["timely"])
            self.assertNotIn("level_watch", view["rows"][0])
            self.assertFalse(view["refresh"]["batches"])

    def test_across_batches_newer_source_is_kept_separate_conflicts_isolated_and_replay_cannot_replace_live(self):
        with TemporaryDirectory() as tmp:
            db = Path(tmp) / "quotes"
            first = live_batch("one", "10:00:00", packet(A, "09:59:50", "trade", 109, receipt="09:59:51"))
            ingest_session(db, *first)
            late = live_batch("two", "10:00:01", packet(A, "09:59:45", "trade", 97, receipt="10:00:00"),
                              packet(B, "10:00:00", "trade", 101))
            ingest_session(db, *late)
            view = public_session(db, late[2], False)
            a, b, c = view["rows"]
            self.assertEqual((a["price"], a["status"], a["fresh"], a["timely"]), (None, "过期", False, False))
            self.assertEqual(a["previous_quote"], dict(source="unit-quote", price="109", source_time=ts("09:59:50"),
                                                       received_time=ts("09:59:51")))
            self.assertEqual((b["price"], c["price"], view["coverage"]["available"]), ("101", None, 1))
            self.assertNotIn("batch_id", json.dumps(view))
            same = live_batch("three", "10:00:02", packet(A, "09:59:50", "trade", 105))
            same[0]["observations"][0]["source_time"] = DAY + "T01:59:50Z"
            ingest_session(db, *same)
            for key in ("three", "four"):
                if key == "four":
                    ingest_session(db, *live_batch(key, "10:00:02", packet(A, "09:59:50", "trade", 109)))
                row = public_session(db, same[2], False)["rows"][0]
                self.assertEqual((row["status"], row["price"], row["relay"]), ("冲突", None, {}))
            with self.assertRaisesRegex(ValueError, "较早"):
                data, permit, _ = live_batch("late", "10:00:01", packet(A, "10:00:01", "trade", 102))
                ingest_session(db, data, permit, same[2])
            with closing(sqlite3.connect(db)) as con:
                run = dict(mode="daily", trade_date=DAY, batch_id="one", as_of=first[0]["as_of"])
                self.assertEqual(session_for_run(con, run)["rows"][0]["price"], "109")
                run["as_of"] = same[0]["as_of"]
                self.assertIsNone(session_for_run(con, run)["rows"][0]["price"])
            valid = live_batch("five", "10:00:03", packet(A, "10:00:03", "trade", 101))
            ingest_session(db, *valid)
            replay, permit, now = live_batch("replay", "10:00:04", packet(A, "10:00:04", "trade", 107))
            replay["mode"] = permit["mode"] = "historical"
            ingest_session(db, replay, permit, now)
            view = public_session(db, now, False)
            self.assertEqual((view["mode"], view["rows"][0]["price"]), ("intraday", "101"))

    def test_different_batch_cannot_extend_quote_or_rights_or_clear_a_halt(self):
        for issue in ("expired", "permission", "halt", "opening"):
            with self.subTest(issue=issue), TemporaryDirectory() as tmp:
                db = Path(tmp) / "quotes"
                quote = packet(A, "09:59:50", "trade", 109)
                first = live_batch("first", "10:00:00", quote, packet(A, "09:25:00", "matched", 99))
                if issue == "expired":
                    first[0]["observations"][0]["payload"]["valid_until"] = ts("10:00:01")
                if issue == "permission":
                    first[1]["valid_until"] = ts("10:00:01")
                if issue == "halt":
                    first[1]["master"]["securities"][A]["trade_status"] = "halted"
                ingest_session(db, *first)
                if issue == "permission":
                    quote = packet(A, "09:59:45", "trade", 97)
                if issue == "opening":
                    quote = packet(A, "09:25:10", "matched", 101)
                second = live_batch("second", "10:00:01", quote)
                ingest_session(db, *second)
                row = public_session(db, second[2], False)["rows"][0]
                self.assertIsNone(row["price"])
                self.assertFalse(row["fresh"] or row["auction"] or "previous_quote" in row)
                self.assertEqual(row["status"], "冲突" if issue in ("halt", "opening") else "过期")

    def test_one_view_and_no_dispatch(self):
        data, permit, now = session_fixture()
        view = analyze_session(data, permit, now)
        a, b, c = view["rows"]
        self.assertEqual((a["price"], b["price"], c["price"]), ("109", "102", None))
        self.assertEqual([r["pct"] for r in view["rows"]], ["+9.00", "+2.00", None])
        self.assertEqual((a["fresh"], b["fresh"], c["suspected"]), (True, False, True))
        self.assertEqual(view["coverage"]["available"], 2)
        self.assertNotIn("intervals_ms", a)
        data["observations"].append(packet(A, "09:59:44", "trade", 108, receipt="09:59:45"))
        self.assertEqual(analyze_session(data, permit, now)["rows"][0]["intervals_ms"], [6000])
        self.assertEqual([r["lane"] for r in view["refresh"]["batches"]], ["event", "focus", "market"])
        self.assertEqual([r["entities"] for r in view["refresh"]["batches"]], [[A], [B], [C]])
        self.assertFalse(view["formal"] or view["refresh"]["enabled"])
        for token in ("private-", "synthetic-origin", "evidence_ref"):
            self.assertNotIn(token, json.dumps(view))

    def test_next_windows_are_distinct_and_do_not_create_requests(self):
        data, permit, now = live_batch("timing", "10:00:00",
            *(packet(e, "10:00:00", "trade", 102) for e in (A, B, C)))
        data["refresh"].update(market_at=["10:05", "13:30"])
        plan = analyze_session(data, permit, now)["refresh"]
        self.assertEqual(plan["batches"], [])
        for lane, seconds in (("focus", 8), ("market", 300)):
            self.assertEqual(datetime.fromisoformat(plan["eligible_at"][lane]), now + timedelta(seconds=seconds))
        data["refresh"]["limits"]["focus"] = 0
        self.assertNotIn("focus", analyze_session(data, permit, now)["refresh"]["eligible_at"])

    def test_focus_frequency_obeys_last_receipt_without_retiming_a_delayed_source(self):
        data, permit, now = live_batch("arrival", "10:00:00",
            packet(B, "09:59:44", "trade", 102, receipt="10:00:00"))
        data["refresh"]["focus_seconds"] = 5
        for seconds, due in ((0, False), (4, False), (5, True)):
            view = analyze_session(data, permit, now + timedelta(seconds=seconds))
            row = view["rows"][1]
            self.assertEqual(row["age_ms"], (16+seconds)*1000)
            self.assertFalse(row["fresh"])
            self.assertEqual(any(B in b["entities"] for b in view["refresh"]["batches"]), due)

    def test_late_older_duplicate_conflict_and_expiry(self):
        data, permit, now = session_fixture()
        old = packet(A, "09:59:40", "trade", 97, receipt="09:59:59")
        data["observations"].extend([old, old])
        view = analyze_session(data, permit, now)
        self.assertEqual(view["rows"][0]["price"], "109")
        data["observations"].reverse()
        self.assertEqual(view, analyze_session(data, permit, now))
        data["observations"].append(packet(A, "09:59:50", "trade", 108))
        a = analyze_session(data, permit, now)["rows"][0]
        self.assertEqual((a["status"], a["price"]), ("冲突", None))
        self.assertIsNone(a["pct"])
        data["observations"].append(packet(A, "09:59:59", "trade", 104, end="10:00:00"))
        self.assertEqual(analyze_session(data, permit, now)["rows"][0]["status"], "过期")

    def test_auction_stages_and_opening_evidence(self):
        for clock, phase in (("09:19:59", "开盘竞价可撤单"), ("09:20:00", "开盘竞价不可撤单"),
                             ("09:24:58", "开盘竞价不可撤单"), ("09:25:00", "开盘撮合"),
                             ("11:31:00", "午休"), ("14:57:00", "收盘集合竞价")):
            view = analyze_session(*session_fixture(clock))
            self.assertEqual(view["phase"], phase)
            a = view["rows"][0]
            if clock < "09:25:00":
                self.assertIsNone(a["pct"])
                self.assertFalse(a["fresh"])
                self.assertNotIn("matched", a["auction"])
            else:
                self.assertEqual(a["auction"]["indicative"]["price"], "102")
                self.assertEqual(a["auction"]["matched"]["price"], "99")
                self.assertTrue(a["auction"]["low_open"])
        data, permit, now = session_fixture()
        data["observations"].append(packet(B, "09:24:59", "matched", 99))
        with self.assertRaises(ValueError):
            analyze_session(data, permit, now)

    def test_close_requires_seal_and_chain_evidence(self):
        data, permit, now = session_fixture("15:00:01")
        board = dict(first_at=ts("10:15:00"), last_at=ts("14:40:00"), sealed=True,
                     breaks=1, seal_shares=100, amount_cny=9000000, previous_streak=1, sector_streak=3)
        data["observations"] += [packet(A, "15:00:00", "close", 110, board=board),
                                 packet(B, "15:00:00", "close", 110),
                                 packet(C, "15:00:00", "close", 106,
                                        board=board | {"seal_shares": 0, "sealed": False})]
        a, b, c = analyze_session(data, permit, now)["rows"]
        self.assertTrue(a["relay"]["confirmed_close"])
        self.assertEqual(a["relay"]["streak"], 2)
        self.assertFalse(b["relay"]["confirmed_close"])
        self.assertFalse(c["relay"]["sealed"])
        board["seal_shares"] = 0
        with self.assertRaises(ValueError):
            analyze_session(data, permit, now)

    def test_focus_exit_pause_t_plus_one_and_exact_age(self):
        data, permit, now = session_fixture()
        data["observations"] += [packet(A, "09:59:59", "focus_out", "合成移出"),
                                 packet(C, "09:59:45", "trade", 102)]
        stocks = permit["master"]["securities"]
        stocks[B]["trade_status"] = "halted"
        stocks[A]["position"] = dict(held=500, bought_today=500, sellable=0, settlement="T+1")
        a, b, c = analyze_session(data, permit, now)["rows"]
        self.assertFalse(a["focus"])
        self.assertIn("T+1 可卖数量为零", a["reasons"])
        self.assertEqual((b["status"], b["price"]), ("暂停", None))
        self.assertTrue(c["fresh"])
        data["as_of"] = ts("10:00:00.000001")
        c = analyze_session(data, permit, now + timedelta(microseconds=1))["rows"][2]
        self.assertFalse(c["fresh"])
        stocks[A]["position"]["sellable"] = 1
        with self.assertRaises(ValueError):
            analyze_session(data, permit, now + timedelta(microseconds=1))

    def test_fair_missing_queue_cancellation_and_backoff(self):
        data, permit, now = session_fixture()
        data["observations"] = []
        policy = data["refresh"]
        policy["limits"] = dict(event=0, focus=0, market=1)
        for entity in (A, B, C, A):
            plan = analyze_session(data, permit, now)["refresh"]
            self.assertEqual(plan["batches"], [dict(lane="market", entities=[entity])])
            policy["after"] = plan["after"]
        policy.update(failures={C: dict(at=ts("09:59:57"), base_seconds=2, consecutive=2, reason="timeout")},
                      in_flight={A: ts("10:00:01"), B: ts("10:00:00")})
        plan = analyze_session(data, permit, now)["refresh"]
        self.assertEqual((plan["waiting"], plan["cancelled"]), ([A, C], [B]))
        self.assertEqual(plan["batches"][0]["entities"], [B])
        policy["failures"][C]["at"] = ts("09:59:56")
        self.assertFalse(analyze_session(data, permit, now)["refresh"]["backoff"])

    def test_no_lookahead_or_unpermitted_real_use(self):
        data, permit, now = session_fixture()
        for bad in ({"sources": ["synthetic-book", "synthetic-quote"]},
                    {"calendar": permit["calendar"] | {"is_open": False}},
                    {"calendar": permit["calendar"] | {"phase": "午休"}},
                    {"master": permit["master"] | {"known_at": ts("10:00:01")}}):
            with self.assertRaises(ValueError):
                analyze_session(data, permit | bad, now)
        for field, bad in (("entity_id", B), ("trade_date", "2026-07-08"), ("batch_id", "earlier")):
            changed = deepcopy(data)
            changed["observations"][0]["payload"][field] = bad
            with self.assertRaises(ValueError):
                analyze_session(changed, permit, now)
        data["mode"] = permit["mode"] = "historical"
        permit["local_analysis_and_archive"] = True
        with self.assertRaises(ValueError):
            analyze_session(data, permit, now)
        for source in permit["sources"]:
            data = json.loads(json.dumps(data).replace(source, source.replace("synthetic", "unit")))
            permit = json.loads(json.dumps(permit).replace(source, source.replace("synthetic", "unit")))
        self.assertEqual(analyze_session(data, permit, now)["mode"], "historical")
        data["mode"] = permit["mode"] = "intraday"
        live = analyze_session(data, permit, now + timedelta(seconds=6))
        self.assertFalse(live["rows"][0]["fresh"])
        self.assertEqual(live["rows"][0]["price"], "109")
        permit["local_analysis_and_archive"] = False
        with self.assertRaises(ValueError):
            analyze_session(data, permit, now)

    def test_continuity_cutoff_restore_and_clock_rollback(self):
        data, permit, now = session_fixture()
        permit["valid_until"] = (now + timedelta(days=2)).isoformat()
        data["mode"] = permit["mode"] = "intraday"
        permit["local_analysis_and_archive"] = True
        data, permit = json.loads(json.dumps([data, permit]).replace("synthetic-", "unit-"))
        with TemporaryDirectory() as tmp:
            db, copy = Path(tmp)/"db", Path(tmp)/"copy"
            self.assertTrue(ingest_session(db, data, permit, now))
            self.assertFalse(ingest_session(db, data, permit, now))
            self.assertIsNone(public_session(db, now, True))
            view = public_session(db, now, False)
            self.assertEqual(view["coverage"]["fresh"], 1)
            self.assertNotIn("private-", json.dumps(view))
            later = now + timedelta(seconds=6)
            self.assertEqual(public_session(db, later, False)["coverage"]["fresh"], 0)
            self.assertIn("回拨", public_session(db, now, False)["unavailable"])
            new = data | dict(as_of=later.isoformat())
            for bad in (data | dict(focus=[]), new | dict(observations=[]),
                        new | dict(focus=[A]), new | dict(as_of=ts("09:59:59"))):
                with self.assertRaises(ValueError):
                    ingest_session(db, bad, permit, later)
            self.assertTrue(ingest_session(db, new, permit, later))
            self.assertIn("过期", public_session(db, now + timedelta(days=1), False)["unavailable"])
            backup(db, copy)
            with closing(sqlite3.connect(copy)) as con, con:
                run = dict(mode="daily", trade_date=DAY, batch_id=BATCH, as_of=ts("10:00:02"))
                self.assertEqual(session_for_run(con, run)["as_of"], data["as_of"])
                self.assertIsNone(session_for_run(con, run | {"batch_id": "other"}))
                con.execute("UPDATE captures SET digest='changed'")
            with self.assertRaises(ValueError):
                backup(copy, Path(tmp)/"rejected")


if __name__ == "__main__":
    unittest.main()
