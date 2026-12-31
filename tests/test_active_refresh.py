"""Virtual feed requests. No sockets, real data, credentials or user devices."""

from contextlib import closing
from copy import deepcopy
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from contracts.observation import parse_timestamp
from tests.test_refresh import Clock, controls, seed
from tests.test_session import A, B, C, DAY, packet, ts
from tests.test_session_proof import proof_fixture
from tests.test_session_selection import history, save_close, screen_fixture
from tianshu.collection_state import RequestPending
from tianshu.pool_archive import _previous
from tianshu.refresh import check_refresh, public_refresh, refresh_source
from tianshu.session_store import ingest_session, public_session


def opening_source(db):
    """A previously received opening match and a distinct, later market scan."""
    save_close(db, _previous(DAY))
    snapshot, permit, _ = screen_fixture(True)
    screen = snapshot.pop("screen")
    screen["payload"].pop("known_at")
    for item in screen["payload"]["opening"]["items"]:
        item.pop("observation_id")
    snapshot.update(as_of=ts("09:25:52"), focus=[])
    return snapshot, permit, Clock("09:26:01"), controls(), screen


class ActiveRefreshTests(TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.db = Path(folder) / "session.sqlite"
        self.policy, self.clock = controls(), Clock()
        self.calls = []

    def quote(self, entity, price=101, *, route="primary", stamp="10:00:01", kind="trade"):
        q = packet(entity, stamp, kind, price)
        q.update(source=self.policy[route]["source"], received_time=self.clock().isoformat())
        q["payload"]["upstream"] = self.policy[route]["upstream"]
        return q

    def process(self, fetch, events=()):
        def source(route, entities):
            self.calls.append((route, entities))
            return fetch(route, entities)
        return refresh_source(self.db, self.policy, source, clock=self.clock, events=events)

    def test_fast_move_replay_fills_only_its_own_gap_from_independent_source(self):
        data, permit, now = seed()
        original = self.quote(A, stamp="09:59:58")
        moved = self.quote(A, "合成异动", kind="move", stamp="09:59:57")
        normal = self.quote(B, stamp="09:59:58")
        for tick in (moved, original, normal):
            tick["received_time"] = ts("10:00:00")
        data.update(observations=[moved, original, normal], focus=[B])
        data["refresh"].update(focus_seconds=30, priority_seconds=10, limits=dict(event=1, focus=2, market=0))
        ingest_session(self.db, data, permit, now)
        self.clock = Clock("10:00:10")

        def fetch(route, entities):
            if route == "primary":
                return [original | dict(received_time=self.clock().isoformat())]
            return [self.quote(A, 104, route=route, stamp="10:00:09")]

        result = self.process(fetch)
        self.assertEqual(self.calls, [("primary", [A]), ("fallback", [A])])
        self.assertEqual([b["status"] for b in result["batches"]], ["conflict", "ok"])
        self.assertEqual((result["accepted"], result["formal"]), (1, False))
        view = public_session(self.db, self.clock(), False)
        self.assertEqual([r["price"] for r in view["rows"]], ["104", "101", None])
        self.clock = Clock("10:00:19.9")
        self.process(lambda *_: self.fail("不能提前复取"))

    def test_first_level_found_mid_sweep_yields_before_last_group_and_resumes_without_refetching(self):
        from tests.test_session import level_watch_fixture
        data, permit, now = level_watch_fixture()
        first = data["observations"][0]
        data["observations"] = []
        data["refresh"].update(batch_size=1, focus_seconds=30, priority_seconds=10)
        ingest_session(self.db, data, permit, now)
        self.clock = Clock("10:00:00")
        self.policy.update(timeout_ms=20000)
        self.policy.pop("fallback")

        def fetch(route, entities):
            entity, = entities
            if entity == A and len(self.calls) == 1:
                return [first | dict(received_time=self.clock().isoformat())]
            if entity == B:
                self.clock.time += timedelta(seconds=10.5)
            return [self.quote(entity, 102, stamp="10:00:10")]

        self.assertEqual(self.process(fetch)["waiting"], [C])
        self.assertEqual(self.process(fetch)["waiting"], [])
        self.assertEqual(self.calls, [("primary", [e]) for e in (A, B, A, C)])
        self.assertFalse(public_session(self.db, self.clock(), False)["formal"])

    def test_fast_slot_expiring_behind_another_group_returns_to_normal_for_a_tracked_stock(self):
        from tests.test_session import level_watch_fixture
        data, permit, now = level_watch_fixture()
        data.update(observations=data["observations"][:1], focus=[A, B])
        data["refresh"].update(batch_size=1, after={"focus": A}, focus_seconds=30,
                               priority_seconds=10, limits=dict(event=0, focus=2, market=0))
        ingest_session(self.db, data, permit, now)
        self.clock = Clock("10:00:10")

        def slow(route, entities):
            self.clock.time += timedelta(seconds=3)
            return [self.quote(entities[0], stamp="10:00:12")]

        self.assertEqual(self.process(slow)["waiting"], [])
        self.assertEqual(self.calls, [("primary", [B])])
        self.clock = Clock("10:00:30")
        self.process(lambda route, ids: [self.quote(A, stamp="10:00:29")])
        self.assertEqual(self.calls, [("primary", [B]), ("primary", [A])])

    def test_imported_move_spends_its_own_attempt_only_once_even_if_the_price_is_replayed(self):
        data, permit, now = seed()
        original = self.quote(A, stamp="09:59:58")
        moved = self.quote(A, "合成异动", kind="move", stamp="09:59:59")
        original["received_time"] = moved["received_time"] = ts("10:00:00")
        data.update(observations=[original, moved], focus=[])
        data["refresh"].update(market_at=["10:20", "13:15"], focus_seconds=30, priority_seconds=10)
        ingest_session(self.db, data, permit, now)
        for time, expected in (("10:00:01", 1), ("10:00:02", 1), ("10:00:10.5", 1), ("10:00:11.2", 2)):
            with self.subTest(time=time):
                self.clock = Clock(time)
                def fetch(route, ids):
                    if time == "10:00:11.2":
                        return [self.quote(A, 104, stamp="10:00:11")]
                    return [original | dict(received_time=self.clock().isoformat())]
                self.process(fetch)
                self.assertEqual(self.calls, [("primary", [A])] * expected)

    def test_failed_priority_with_no_price_preempts_hint_and_first_market_batch(self):
        data, permit, now = seed()
        moved = self.quote(A, "合成异动", kind="move", stamp="09:59:57")
        moved["received_time"] = ts("10:00:00")
        data.update(observations=[moved], focus=[B])
        data["refresh"].update(focus_seconds=30, priority_seconds=10, batch_size=1,
                               failures={A: dict(at=ts("10:00:00"), base_seconds=2, consecutive=1, reason="timeout")})
        ingest_session(self.db, data, permit, now)
        self.clock = Clock("10:00:09")
        def slow(route, entities):
            self.clock.time += timedelta(seconds=2)
            self.calls.append((route, entities))
            return [self.quote(entities[0], stamp="10:00:11")]
        refresh_source(self.db, self.policy, slow, clock=self.clock, _hint=lambda *_a, **_kw: self.fail("低频应让行"))
        self.assertEqual(self.calls, [("primary", [B])])

    def test_expired_move_no_longer_spends_event_budget_at_dispatch(self):
        data, permit, now = seed()
        moves = [self.quote(e, "合成异动", kind="move", stamp="09:59:59") for e in (A, B)]
        for move in moves:
            move["received_time"] = ts("10:00:00")
        moves[1]["payload"]["valid_until"] = ts("10:00:03")
        data.update(observations=moves, focus=[])
        data["refresh"].update(market_at=["10:20", "13:15"], focus_seconds=30, priority_seconds=10,
                               limits=dict(event=2, focus=2, market=0))
        ingest_session(self.db, data, permit, now)

        def slow(route, entities):
            self.clock.time += timedelta(seconds=2)
            return [self.quote(entities[0], stamp="10:00:04")]

        self.assertEqual(self.process(slow)["waiting"], [])
        self.assertEqual(self.calls, [("primary", [A])])

    def test_queued_move_expiry_restores_the_normal_interval_from_the_previous_failure(self):
        data, permit, now = seed()
        moved = self.quote(A, "合成异动", kind="move", stamp="09:59:57")
        moved["received_time"] = ts("10:00:00")
        moved["payload"]["valid_until"] = ts("10:00:11")
        failure = dict(at=ts("10:00:00"), base_seconds=2, consecutive=1, reason="timeout")
        data.update(observations=[moved], focus=[A, B])
        data["refresh"].update(after={"focus": A}, failures={A: failure}, market_at=["10:20", "13:15"],
                               focus_seconds=30, priority_seconds=10,
                               limits=dict(event=1, focus=2, market=0))
        ingest_session(self.db, data, permit, now)
        self.clock = Clock("10:00:10")

        def slow(route, entities):
            self.clock.time += timedelta(seconds=2)
            return [self.quote(entities[0], stamp="10:00:12")]

        self.assertEqual(self.process(slow)["waiting"], [])
        self.assertEqual(self.calls, [("primary", [B])])

    def test_active_move_waits_for_both_its_own_interval_and_the_source_backoff(self):
        data, permit, now = seed()
        moved = self.quote(A, "合成异动", kind="move", stamp="09:59:57")
        moved["received_time"] = ts("10:00:00")
        data.update(observations=[moved], focus=[])
        data["refresh"].update(focus_seconds=30, priority_seconds=10, limits=dict(event=1, focus=1, market=0))
        ingest_session(self.db, data, permit, now)
        self.policy.pop("fallback")
        self.policy.update(base_seconds=6)
        for time, expected in (("10:00:01", 1), ("10:00:08", 1), ("10:00:11.1", 2),
                               ("10:00:21.2", 2), ("10:00:23.2", 3)):
            with self.subTest(time=time):
                self.clock = Clock(time)
                self.process(lambda *_: [])
                self.assertEqual(len(self.calls), expected)

    def test_subscription_priority_merging_and_no_repeat_before_due(self):
        data, permit, now = seed()
        data.update(observations=[], focus=[B, C])
        ingest_session(self.db, data, permit, now)
        event = self.quote(C, "原始事件", kind="move", stamp="10:00:00")
        self.assertEqual(self.process(lambda r, ids: [self.quote(ids[0])], [event])["accepted"], 4)
        self.assertEqual(self.calls, [("primary", [e]) for e in (C, B, A)])
        self.calls.clear()
        report = self.process(None, [event | dict(received_time=self.clock().isoformat())])
        self.assertEqual((self.calls, report["accepted"], report["discarded"]), ([], 0, 1))
        self.clock.time += timedelta(seconds=9)
        report = self.process(lambda r, ids: [self.quote(ids[0], stamp="10:00:10") for _ in range(2)])
        self.assertEqual(self.calls, [("primary", [C])])
        self.assertEqual((report["accepted"], report["discarded"]), (1, 1))

    def test_only_missing_symbols_fill_and_prior_batch_already_visible(self):
        data, permit, now = seed()
        data.update(observations=[], focus=[])
        data["refresh"].update(batch_size=3, limits=dict(market=3, focus=1, event=1))
        ingest_session(self.db, data, permit, now)

        def fetch(route, ids):
            if route == "primary":
                return [self.quote(A), self.quote(B, 0), self.quote(C, route="fallback")]
            seen = public_session(self.db, self.clock(), False)
            self.assertEqual([r["price"] for r in seen["rows"]], ["101", None, None])
            return [self.quote(e, 103, route=route) for e in ids]

        stats = self.process(fetch)
        self.assertEqual(self.calls, [("primary", [A, B, C]), ("fallback", [B, C])])
        self.assertEqual((stats["accepted"], stats["rejected"], stats["batches"][0]["status"]),
                         (3, 1, "zero_fields"))
        self.assertEqual(public_refresh(self.db, self.clock(), False), stats)

    def test_scheduled_wait_preserves_prior_receipts_and_retries_the_unattempted_symbol_first(self):
        data, permit, now = seed()
        data.update(observations=[], focus=[])
        data["refresh"].update(batch_size=1, limits=dict(market=2, focus=1, event=1))
        ingest_session(self.db, data, permit, now)
        due = self.clock.time + timedelta(milliseconds=500)

        def wait(route, ids):
            if ids == [A]:
                return [self.quote(A)]
            raise RequestPending(due)

        with self.assertRaises(RequestPending) as caught:
            self.process(wait)
        self.assertEqual(caught.exception.due, due)
        self.assertEqual(self.calls, [("primary", [A]), ("primary", [B])])
        stats = public_refresh(self.db, self.clock(), False)
        self.assertEqual((stats["accepted"], stats["waiting"], stats["backoff"]), (1, [B, C], []))
        self.assertEqual([b["status"] for b in stats["batches"]], ["ok"])
        self.assertTrue(all(c["consecutive"] == 0 for c in stats["circuits"].values()))
        self.assertEqual([r["price"] for r in public_session(self.db, self.clock(), False)["rows"]],
                         ["101", None, None])
        self.clock.time = due
        self.calls.clear()
        self.assertEqual(self.process(lambda r, ids: [self.quote(ids[0])])["accepted"], 2)
        self.assertEqual(self.calls, [("primary", [B]), ("primary", [C])])

    def native_plan(self):
        from tests.test_auto_session import live_profile
        from tianshu.ths_schedule import ENDPOINTS, HOST

        data, permit, _ = seed()
        data.update(focus=[])
        data["refresh"].update(batch_size=1, limits=dict(event=0, focus=0, market=3))
        plan = live_profile("https://offline.invalid/", data, permit)
        plan["financial_api"] = dict(key_file="/not-read", valid_seconds=600, auction=False)
        plan["routes"]["primary"].update(url=ENDPOINTS["primary"], source=HOST, upstream=HOST, min_interval_ms=500)
        plan["sources"].append(HOST)
        return plan, permit

    def test_native_wait_obeys_shared_budget_and_survives_restart_before_deadline(self):
        from tianshu.collection import Reader
        from tianshu.scheduler import run
        from tianshu.ths_schedule import HOST

        plan, permit = self.native_plan()
        reader = Reader(self.db, plan, self.clock)
        last = self.clock.time
        reader.state["budgets"][HOST] = dict(count=1, last=last.isoformat())
        reader.save()

        def metadata(url, *args, **kw):
            self.assertEqual(url.path, "/context")
            return json.dumps({k: permit[k] for k in ("calendar", "master")}).encode()

        with (patch("tianshu.collection._download", side_effect=metadata) as calls,
              patch("tianshu.ths_schedule.credential", side_effect=AssertionError)):
            for _ in range(2):
                job = run(self.db, plan, clock=self.clock, once=True)["session"]
                self.assertEqual(job["state"], "waiting")
                self.assertEqual(parse_timestamp(job["next"]), last + timedelta(milliseconds=500))
            self.assertEqual(calls.call_count, 1)
        self.assertEqual(Reader(self.db, plan, self.clock).state["budgets"][HOST]["count"], 1)
        stats = public_refresh(self.db, self.clock(), False)
        self.assertEqual((stats["batches"], stats["waiting"], stats["backoff"]), ([], [A, B, C], []))

    def test_spent_native_quota_is_not_a_short_interval_wait(self):
        from tianshu.collection import Reader
        from tianshu.scheduler import run
        from tianshu.ths_schedule import HOST

        plan, permit = self.native_plan()
        del plan["routes"]["fallback"]
        plan["intraday"]["trip_after"] = 1
        reader = Reader(self.db, plan, self.clock)
        used = plan["routes"]["primary"]["daily_limit"]
        reader.state["budgets"][HOST] = dict(count=used, last=self.clock.time.isoformat())
        reader.save()
        metadata = json.dumps({k: permit[k] for k in ("calendar", "master")}).encode()
        with (patch("tianshu.collection._download", return_value=metadata) as calls,
              patch("tianshu.ths_schedule.credential", side_effect=AssertionError)):
            job = run(self.db, plan, clock=self.clock, once=True)["session"]
        self.assertEqual((job["state"], calls.call_count), ("partial", 1))
        self.assertEqual(Reader(self.db, plan, self.clock).state["budgets"][HOST]["count"], used)
        stats = public_refresh(self.db, self.clock(), False)
        self.assertEqual(stats["batches"][0]["status"], "rate_limit")
        self.assertEqual(stats["circuits"]["primary"]["state"], "熔断")

    def test_one_generic_batch_preserves_source_clocks_and_local_receipt(self):
        from tests.test_auto_session import live_profile, wire
        from tianshu.scheduler import run

        snapshot, permit, _ = proof_fixture()
        snapshot.update(focus=[])
        snapshot["refresh"].update(batch_size=3, limits=dict(market=3, focus=1, event=1))
        plan = live_profile("https://offline.invalid/", snapshot, permit)
        del plan["routes"]["fallback"]
        stamps = ("10:00:01", "09:59:00", "09:55:00")

        def fetch(url, query, *args, before_send):
            before_send()
            if url.path == "/context":
                context = {k: permit[k] for k in ("calendar", "master", "market_roster")}
                return json.dumps(dict(context, clock_samples=snapshot["clock_samples"])).encode()
            self.assertEqual((url.path, query["entity_id"]), ("/primary", [A, B, C]))
            values = [wire(self.quote(k, stamp=t)) for k, t in zip(query["entity_id"], stamps)]
            if bad:
                values[1]["source_time"] = None
                values[2]["received_time"] = ts("10:00:01")
            return json.dumps(values).encode()

        for bad in (False, True):
            db = self.db.with_name(f"generic-{bad}.sqlite")
            with patch("tianshu.collection._download", side_effect=fetch) as calls:
                job = run(db, plan, clock=self.clock, once=True)["session"]
            self.assertEqual(calls.call_count, 2)
            self.assertEqual((job["accepted"], job["rejected"]), (1, 2) if bad else (3, 0))
            view = public_session(db, self.clock(), False)
            self.assertEqual(view["coverage"]["market"]["covered_10m"], not bad)
            self.assertEqual(view["coverage"]["timely"], 1)
            if not bad:
                self.assertEqual([r["source_time"] for r in view["rows"]], list(map(ts, stamps)))
                self.assertEqual(len({r["received_time"] for r in view["rows"]}), 1)
            self.assertFalse(view["formal"])

    def test_rate_limit_backoff_and_small_probe_use_original_scheduler_after_restart(self):
        data, permit, now = seed()
        data.update(observations=[], focus=[])
        data["refresh"].update(batch_size=2, limits=dict(market=3, focus=1, event=1))
        self.policy.update(trip_after=1)
        del self.policy["fallback"]
        ingest_session(self.db, data, permit, now)

        def limited(route, entities):
            raise ConnectionRefusedError("not permitted to record this detail")

        report = self.process(limited)
        self.assertEqual((report["batches"][0]["status"], report["batches"][0]["received_time"]),
                         ("rate_limit", None))
        self.assertEqual(report["circuits"]["primary"]["state"], "熔断")
        self.assertNotIn("permitted", str(report))
        self.assertTrue(self.process(None)["backoff"])
        self.assertEqual(self.calls, [("primary", [A, B])])
        self.clock.time += timedelta(seconds=3)
        restored = self.process(lambda r, ids: [self.quote(e, stamp="10:00:04") for e in ids])
        self.assertTrue(restored["batches"][0]["probe"])
        self.assertEqual(self.calls[1], ("primary", [A]))
        self.assertEqual(restored["circuits"]["primary"]["state"], "正常")

    def test_deadline_timeout_does_not_stall_other_lanes_or_replace_good_quotes(self):
        ingest_session(self.db, *seed())

        def fetch(route, ids):
            if route == "fallback":
                # A is overdue for a focus update, but its previous print is newer.
                return [self.quote(A, 107, route=route, stamp="09:59:40")]
            if ids == [A]:
                self.clock.time += timedelta(milliseconds=self.policy["timeout_ms"])
                return [self.quote(A, 108)]
            return [self.quote(ids[0], 104, stamp="10:00:06")]

        report = self.process(fetch)
        self.assertEqual((report["cancelled"], report["batches"][0]["status"]), (1, "timeout"))
        self.assertEqual(self.calls, [("primary", [A]), ("fallback", [A]), ("primary", [B]), ("primary", [C])])
        result = public_session(self.db, self.clock(), False)
        self.assertEqual([r["price"] for r in result["rows"]], ["109", "104", "104"])
        self.assertEqual(result["rows"][0]["source_time"], ts("09:59:50"))

    def test_fallback_rechecks_expiry_and_market_window_after_primary_timeout(self):
        data, permit, now = proof_fixture()
        data["focus"] = [A, B, C]
        data["refresh"].update(batch_size=3, limits=dict(event=0, focus=3, market=3))
        next(p for p in data["observations"] if p["entity_id"] == A and
             p["payload"]["kind"] == "trade")["payload"]["valid_until"] = ts("10:00:03")
        ingest_session(self.db, data, permit, now)

        def fetch(route, ids):
            if route == "primary":
                self.clock.time += timedelta(milliseconds=self.policy["timeout_ms"])
                raise TimeoutError
            return [self.quote(e, 101, route=route, stamp="10:00:06") for e in ids]

        report = self.process(fetch)
        # A expired during the attempt, C is outside ten minutes. B's basic
        # price survives but the failed focus refresh has missed its own deadline.
        self.assertEqual(self.calls, [("primary", [A, B, C]), ("fallback", [A, B, C])])
        self.assertTrue(report["coverage"]["market"]["covered_10m"])
        rows = public_session(self.db, self.clock(), False)["rows"]
        self.assertEqual([r["price"] for r in rows], ["101", "101", "101"])
        self.assertTrue(rows[1]["timely"])

    def test_failed_event_request_does_not_refetch_a_current_basic_quote(self):
        data, permit, now = seed()
        data["focus"] = []
        data["observations"] = [p for p in data["observations"] if p["payload"]["kind"] != "focus_in"]
        data["refresh"]["limits"] = dict(event=1, focus=0, market=0)
        ingest_session(self.db, data, permit, now)
        self.process(lambda *args: [])
        self.assertEqual(self.calls, [("primary", [A])])
        self.assertEqual(public_session(self.db, self.clock(), False)["rows"][0]["price"], "109")

    def test_no_requests_without_rights_and_no_late_delivery_after_phase_change(self):
        data, permit, now = seed()
        ingest_session(self.db, data, permit, now)
        self.policy["primary"]["source"] = "other"
        with self.assertRaises(ValueError):
            self.process(None)
        self.assertFalse(self.calls)
        self.policy = controls()

        def hop(route, ids):
            quote = self.quote(ids[0])
            self.clock.time = Clock("11:30:01").time
            return [quote]

        with self.assertRaisesRegex(ValueError, "交易阶段"):
            self.process(hop)
        self.assertEqual(self.calls, [("primary", [A])])
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM captures").fetchone(), (1,))

    def test_expired_quote_cannot_be_retimed_or_restored_by_a_new_receipt(self):
        data, permit, now = seed()
        original = data["observations"][-1]
        original["payload"]["valid_until"] = ts("10:00:01")
        data.update(focus=[B], observations=[original])
        data["refresh"]["limits"]["market"] = 0
        ingest_session(self.db, data, permit, now)
        del self.policy["fallback"]
        self.policy["trip_after"] = 1

        def outage(route, ids):
            raise TimeoutError

        self.process(outage)
        self.clock.time += timedelta(seconds=3)
        self.calls.clear()

        def replay(route, ids):
            return [self.quote(B, 102, stamp="09:59:39"), self.quote(B, 103, stamp="09:59:38")]

        report = self.process(replay)
        self.assertEqual((self.calls, report["accepted"], report["discarded"]), ([("primary", [B])], 0, 2))
        self.assertTrue(report["batches"][0]["probe"])
        self.assertEqual(report["circuits"]["primary"]["state"], "熔断")
        row = public_session(self.db, self.clock(), False)["rows"][1]
        self.assertEqual((row["price"], row["status"], row["received_time"]), (None, "过期", ts("09:59:39")))
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM captures").fetchone(), (1,))

    def test_original_opening_scan_freezes_only_against_received_matches(self):
        data, rights, self.clock, self.policy, screen = opening_source(self.db)
        ingest_session(self.db, data, rights, self.clock())
        screen["received_time"] = self.clock().isoformat()
        wrong = screen["payload"]["opening"]["items"][0]
        wrong["observation_id"] = "wrong"
        self.assertEqual(self.process(None, [screen])["rejected"], 1)
        del wrong["observation_id"]
        self.assertEqual(self.process(None, [screen])["screens"], 1)
        self.assertEqual(self.process(None, [screen])["screens"], 0)
        result = public_session(self.db, self.clock(), False)
        self.assertFalse(self.calls)
        self.assertEqual(result["screens"][0]["count"], 1)
        entry = result["rows"][0]["screens"][0]
        self.assertEqual((entry["first_price"], entry["formal"]), ("10.2", False))
        with closing(sqlite3.connect(self.db)) as con:
            self.assertEqual(con.execute("SELECT count(*) FROM session_screens").fetchone(), (1,))
            check_refresh(con)

    def test_momentum_joins_automatic_receipts_without_fetching_them_again(self):
        history(self.db)
        data, permit, now = screen_fixture()
        screen, quotes = data.pop("screen"), data["observations"]
        data.update(observations=[], focus=[], as_of=ts("09:59:51"))
        data["refresh"]["batch_size"] = data["refresh"]["limits"]["market"] = 2
        self.clock = Clock("09:59:51")
        ingest_session(self.db, data, permit, self.clock())
        self.process(lambda r, ids: [q | dict(received_time=self.clock().isoformat()) for q in quotes])
        self.clock.time = now + timedelta(seconds=1)
        screen["received_time"] = self.clock().isoformat()
        del screen["payload"]["known_at"]
        for quote in screen["payload"]["quotes"]["items"]:
            del quote["observation_id"], quote["received_time"]
        self.assertEqual(self.process(None, [screen])["screens"], 1)
        self.assertEqual(self.calls, [("primary", [A, B])])
        result = public_session(self.db, self.clock(), False)
        self.assertEqual(result["screens"][0]["order"], [A, B])
        self.assertFalse(any(row["screens"][0]["formal"] for row in result["rows"]))

        # A later batch carries a completed scan alongside a newer trade for B.
        # The scan used the prior receipt, while the current price must advance.
        self.clock.time = now + timedelta(seconds=4)
        screen.update(source_time=ts("10:00:02"))
        screen["payload"]["captured_at"] = screen["source_time"]
        move = self.quote(B, "异动", kind="move", stamp="10:00:03")

        def combined(route, ids):
            tick = deepcopy(quotes[1])
            tick.update(source_time=ts("10:00:03"), received_time=self.clock().isoformat())
            tick["payload"]["price_cny_unadjusted"] = 11
            return [tick, screen | dict(received_time=tick["received_time"])]

        report = self.process(combined, [move])
        self.assertEqual((self.calls[-1], report["screens"], report["rejected"]), (("primary", [B]), 1, 0))
        row = public_session(self.db, self.clock(), False)["rows"][1]
        self.assertEqual((row["price"], row["screens"][0]["latest_at"], row["screens"][0]["state"]),
                         ("11", ts("10:00:02"), "报价已变，待重新筛选"))

    def test_only_delayed_focus_trade_is_supplemented_and_older_fallback_cannot_replace_it(self):
        data, permit, now = seed()
        data.update(observations=[], focus=[A, B])
        data["refresh"].update(batch_size=3, limits=dict(event=1, focus=2, market=3))
        ingest_session(self.db, data, permit, now)

        def fetch(route, ids):
            if route == "fallback":
                return [self.quote(A, 101, route=route, stamp="09:59:40")]
            return [self.quote(e, 104, stamp="10:00:01" if e == B else "09:59:46") for e in ids]

        self.process(fetch)
        self.assertEqual(self.calls, [("primary", [A, B]), ("fallback", [A]), ("primary", [C])])
        rows = public_session(self.db, self.clock(), False)["rows"]
        self.assertEqual([r["price"] for r in rows], ["104"] * 3)
        self.assertEqual([r["fresh"] for r in rows], [False, True, False])

    def test_local_viewer_reselects_after_read_and_rechecks_roster_expiry_and_archive(self):
        from tianshu.session_receipt import _decode
        from tianshu.session_store import session_reader
        data, permit, now = seed()
        ingest_session(self.db, data, permit, now)
        start = self.clock.time
        calls = []

        def during_read():
            calls.append(1)
            if len(calls) == 2:
                # This write must be possible between the initial read and
                # the final projection, even from a separate connection.
                self.process(lambda route, keys: [self.quote(e, 105, route=route) for e in keys])
            return self.clock()

        viewer = session_reader(self.db, False, during_read)
        with patch("tianshu.session_receipt._decode", wraps=_decode) as decode:
            new = viewer()
            self.assertEqual([r["price"] for r in new["rows"]], ["105"] * 3)
            new["rows"][0]["auction"]["matched"]["price"] = "108"
            self.clock.time = start + timedelta(seconds=16)
            refreshed = viewer()
            self.assertEqual(refreshed["rows"][0]["auction"]["matched"]["price"], "99")
            self.assertFalse(any(row["fresh"] for row in refreshed["rows"]))
            # One cold read in the viewer and one in the independent writer.
            self.assertEqual(decode.call_count, 2)
        with closing(sqlite3.connect(self.db)) as con:
            latest = con.execute("SELECT * FROM captures ORDER BY rowid DESC LIMIT 1").fetchone()
        previous, original = _decode(latest)
        original["master"]["securities"][A].update(trade_status="suspended", tradable=False)
        original["master"]["known_at"] = previous["as_of"]
        previous["as_of"] = self.clock().isoformat()
        ingest_session(self.db, previous, original, self.clock())
        row = viewer()["rows"][0]
        self.assertEqual((row["price"], row["status"]), (None, "暂停"))
        self.clock.time = parse_timestamp(permit["valid_until"])
        self.assertIn("授权已到期", viewer()["unavailable"])
        with closing(sqlite3.connect(self.db)) as con:
            con.execute("UPDATE captures SET frozen=frozen||' ' WHERE rowid=(SELECT max(rowid) FROM captures)")
            con.commit()
        with self.assertRaisesRegex(ValueError, "摘要"):
            viewer()

    def delayed_projection(self, fetch):
        from tianshu.refresh import _trial

        def slow(*args):
            result = _trial(*args)
            self.clock.time = max(self.clock.time, parse_timestamp(ts("10:00:03")))
            return result

        with patch("tianshu.refresh._trial", side_effect=slow):
            return self.process(fetch)

    def test_expiry_during_projection_only_cancels_that_security(self):
        self.clock = Clock("10:00:02")
        data, permit, now = seed()
        data.update(observations=[], focus=[], suspected=[])
        permit["master"]["securities"].pop(C)
        data["refresh"].update(batch_size=2, limits=dict(market=2, focus=0, event=0))
        ingest_session(self.db, data, permit, now)

        def fetch(route, entities):
            values = []
            for e in entities:
                early = route == "primary" and e == A
                value = self.quote(e, 101 if e == A else 103, route=route,
                                   stamp="09:59:48" if early else "10:00:02")
                value["payload"]["valid_until"] = ts("10:00:03" if early else "10:00:17")
                values.append(value)
            return values

        stats = self.delayed_projection(fetch)
        self.assertEqual(self.calls, [("primary", [A, B]), ("fallback", [A])])
        self.assertEqual((stats["cancelled"], stats["accepted"]), (1, 2))
        rows = public_session(self.db, self.clock(), False)["rows"]
        self.assertEqual([(r["price"], r["source"]) for r in rows],
                         [("101", "unit-fill"), ("103", "unit-quote")])

    def test_one_late_print_cannot_suppress_a_distinct_newer_tick(self):
        data, permit, now = seed()
        data.update(observations=[], focus=[], suspected=[])
        permit["master"]["securities"].pop(B)
        permit["master"]["securities"].pop(C)
        ingest_session(self.db, data, permit, now)

        def fetch(route, entities):
            early = self.quote(A, 103, stamp="09:59:48")
            early["payload"]["valid_until"] = ts("10:00:03")
            current = self.quote(A, 101, stamp="10:00:02")
            current["payload"]["valid_until"] = ts("10:00:17")
            return [current, early]

        stats = self.delayed_projection(fetch)
        self.assertEqual(self.calls, [("primary", [A])])
        self.assertEqual((stats["cancelled"], stats["accepted"]), (1, 1))
        row, = public_session(self.db, self.clock(), False)["rows"]
        self.assertEqual((row["price"], row["source_time"]), ("101", ts("10:00:02")))

    def test_earlier_validity_never_picks_a_winner_from_a_same_time_conflict(self):
        data, permit, now = seed()
        data.update(observations=[], focus=[], suspected=[])
        permit["master"]["securities"].pop(B)
        permit["master"]["securities"].pop(C)
        ingest_session(self.db, data, permit, now)
        del self.policy["fallback"]

        def fetch(route, entities):
            short = self.quote(A, 103)
            short["payload"]["valid_until"] = ts("10:00:03")
            other = self.quote(A, 101)
            other["payload"]["valid_until"] = ts("10:00:15")
            return [other, short]

        stats = self.delayed_projection(fetch)
        self.assertEqual((stats["cancelled"], stats["accepted"]), (2, 0))
        row, = public_session(self.db, self.clock(), False)["rows"]
        self.assertIsNone(row["price"])

    def test_conflicting_focus_events_do_not_hide_an_unrelated_move(self):
        data, rights, now = seed()
        data.update(observations=[], focus=[], suspected=[])
        data["refresh"].update(batch_size=2, limits=dict(market=0, focus=0, event=2))
        ingest_session(self.db, data, rights, now)
        incoming = [self.quote(B, "合成异动", kind="move")]
        incoming.extend(self.quote(A, "合成变更", kind=k) for k in ("focus_in", "focus_out"))
        stats = self.process(lambda route, keys: [self.quote(e) for e in keys], incoming)
        self.assertEqual((stats["rejected"], self.calls), (2, [("primary", [B])]))
        left, right, _ = public_session(self.db, self.clock(), False)["rows"]
        self.assertFalse(left["events"])
        self.assertEqual((right["price"], right["events"][0]["reason"]), ("101", "合成异动"))

    def test_sibling_expiry_never_discards_evidence_that_pauses_an_existing_signal(self):
        from tests.test_session_signals import confirmed, pending

        del self.policy["fallback"]
        for expiry, cancelled, falling in (("10:00:04", 0, False), ("10:00:03", 1, False),
                                            ("10:00:03", 1, True)):
            with self.subTest(expiry=expiry, falling=falling):
                self.db = self.db.with_name(f"signal-{cancelled}-{falling}.sqlite")
                self.clock = Clock("10:00:02")
                history(self.db)
                data, rights, now = confirmed()
                data.update(focus=[A, B])
                data["refresh"].update(batch_size=2, limits=dict(market=0, focus=2, event=0))
                ingest_session(self.db, data, rights, now)
                self.assertEqual(pending(self.db, now)[0]["state"], "待审核")

                def contradictory(route, ids):
                    self.assertEqual(ids, [A, B])
                    a, b = deepcopy(data["observations"][:2])
                    a["received_time"] = self.clock().isoformat()
                    if falling:
                        a["source_time"] = ts("10:00:02")
                        a["payload"].update(price_cny_unadjusted=10, valid_until=ts("10:00:12"))
                    else:
                        a["payload"]["trade_detail"] = dict(name="合成0", volume=10_000, volume_unit="share",
                                                            amount=100_000, amount_unit="CNY")
                    b.update(source_time=ts("09:59:53"), received_time=self.clock().isoformat())
                    b["payload"]["valid_until"] = ts(expiry)
                    return [a, b]

                stats = self.delayed_projection(contradictory)
                self.assertEqual(stats["cancelled"], cancelled)
                view = public_session(self.db, self.clock(), False)
                self.assertFalse(view["formal"])
                queue = pending(self.db, self.clock())
                if falling:
                    self.assertEqual(view["rows"][0]["price"], "10")
                    self.assertCountEqual([(s["state"], s["change"]) for s in queue],
                                          [("待审核", "已撤回"), ("已撤回", "有效")])
                else:
                    self.assertCountEqual([s["state"] for s in queue], ["暂停待核", "已被更新"])

    def test_a_concurrent_read_can_advance_the_clock_but_a_real_rollback_still_stops(self):
        from contextlib import contextmanager
        from tianshu.journal import _transaction, _utc
        from tianshu.session_store import _clock_progress
        data, rights, now = seed()
        data.update(observations=[], focus=[], suspected=[])
        data["refresh"].update(batch_size=3, limits=dict(market=3, focus=0, event=0))
        ingest_session(self.db, data, rights, now)
        overlap = []

        @contextmanager
        def before_write(db, instant):
            if self.calls and not overlap:
                # Another connection read the tape while the quote writer
                # was preparing its commit, before it acquired the DB lock.
                current = self.clock()
                overlap.append(current)
                with _transaction(db, current) as (con, _):
                    self.assertTrue(_clock_progress(con, _utc(current)))
            with _transaction(db, instant) as locked:
                yield locked

        with (patch("tianshu.refresh._transaction", before_write),
              patch("tianshu.session_store._transaction", before_write)):
            stats = self.process(lambda route, keys: [self.quote(e, route=route) for e in keys])
        self.assertEqual(stats["accepted"], 3)
        self.assertGreaterEqual(parse_timestamp(stats["checked_at"]), overlap[0])
        self.assertEqual(public_session(self.db, self.clock(), False)["coverage"]["available"], 3)
        self.clock.time -= timedelta(seconds=1)
        with self.assertRaisesRegex(ValueError, "回拨"):
            self.process(None)

    def test_slow_market_sweep_hands_back_to_due_focus_then_continues_from_last_receipt(self):
        data, permit, now = seed()
        data.update(observations=[], focus=[C], suspected=[])
        data["refresh"].update(batch_size=1, focus_seconds=5, limits=dict(market=3, focus=1, event=0))
        ingest_session(self.db, data, permit, now)

        def fetch(route, entities):
            self.clock.time += timedelta(seconds=3)
            return [self.quote(entities[0], stamp=self.clock.time.strftime("%H:%M:%S"))]

        # Source clocks are two seconds behind receipt. Two three-second
        # replies must not start a third request ahead of the next focus slot.
        def lagged(route, entities):
            ticks = fetch(route, entities)
            ticks[0]["source_time"] = (self.clock.time - timedelta(seconds=2)).isoformat()
            return ticks

        first = self.process(lagged)
        self.assertEqual(self.calls, [("primary", [C]), ("primary", [A])])
        self.assertEqual((first["accepted"], first["waiting"]), (2, [B]))
        self.clock.time += timedelta(seconds=2)
        second = self.process(lagged)
        self.assertEqual(self.calls[2:], [("primary", [C]), ("primary", [B])])
        self.assertEqual((second["accepted"], second["waiting"]), (2, []))

    def test_focus_already_due_in_one_second_interrupts_a_new_sweep(self):
        data, permit, now = seed()
        quote = self.quote(C, stamp="09:59:58")
        quote["received_time"] = ts("09:59:58")
        data.update(observations=[quote], focus=[C], suspected=[])
        data["refresh"].update(batch_size=1, focus_seconds=5, limits=dict(market=3, focus=1, event=0))
        ingest_session(self.db, data, permit, now)

        def fetch(route, entities):
            self.clock.time += timedelta(seconds=2)
            return [self.quote(entities[0], stamp=self.clock.time.strftime("%H:%M:%S"))]

        self.assertEqual(self.process(fetch)["waiting"], [B])
        self.process(fetch)
        self.assertEqual(self.calls, [("primary", [A]), ("primary", [C]), ("primary", [B])])
