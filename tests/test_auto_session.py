"""Whole worker, real loopback HTTP and fictitious trading clock. No inbox or session import."""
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
from tests.test_session import A, B, C, packet, ts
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
