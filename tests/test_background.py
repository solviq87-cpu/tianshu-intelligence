"""Only disposable local storage, injected wall clocks and loopback sources."""
from argparse import ArgumentParser
from contextlib import contextmanager
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from unittest.mock import patch

from tests.test_auto_events import daily, Subscription
from tests.test_collection import endpoint, feeds, inputs
from tianshu import owner, scheduler
from tianshu.background import launch, request_stop, schedule_status
from tianshu.collection import Reader
from tianshu.maintenance import status
from tianshu.scheduler import run


@skipUnless(os.name == "posix" and hasattr(os, "fork"), "requires a POSIX local scheduler")
class BackgroundTests(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "local.sqlite"
        self.plan, _, at = inputs("http://127.0.0.1:1/")
        self.at = at - timedelta(hours=2)

    def start(self):
        def start(ready):
            run(self.db, self.plan, clock=lambda: self.at, ready=ready,
                current=lambda: not self.db.with_suffix(".revoked").exists())
        child = launch(start)
        self.addCleanup(self.reap, child)
        return child

    def reap(self, child):
        try:
            if not os.waitpid(child, os.WNOHANG)[0]:
                self.db.with_suffix(".revoked").touch()
                self.assertTrue(os.waitpid(child, 0)[0])
        except ChildProcessError:
            pass

    def wait_for_exit(self, child, expected):
        limit = monotonic() + 5
        while monotonic() < limit:
            pid, code = os.waitpid(child, os.WNOHANG)
            if pid:
                self.assertEqual(os.waitstatus_to_exitcode(code), expected)
                return
            sleep(.03)
        self.fail("scheduler did not exit")

    def test_single_detached_instance_stop_restart_and_revocation(self):
        db = self.db
        self.assertIsNone(schedule_status(db))
        child = self.start()
        self.assertEqual(os.getsid(child), child)
        with self.assertRaises(ValueError):
            self.start()
        data = status(db, self.at, False)["schedule"]
        self.assertEqual(data["state"], "running")
        self.assertNotIn("token", json.dumps(data))
        self.assertNotIn("schedule", status(db, self.at, True))
        request_stop(db)
        self.wait_for_exit(child, 0)
        stopped = schedule_status(db)
        self.assertEqual((stopped["state"], stopped["next_at"]), ("stopped", None))
        with self.assertRaises(ValueError):
            request_stop(db)
        child = self.start()
        self.assertEqual(schedule_status(db)["state"], "running")
        db.with_suffix(".revoked").touch()
        self.wait_for_exit(child, 1)
        self.assertEqual(schedule_status(db)["state"], "failed")

    def test_start_requires_valid_grant_and_lost_lock_is_not_live(self):
        self.plan["automated_collection"] = False
        with self.assertRaises(ValueError):
            self.start()
        self.assertIsNone(schedule_status(self.db))
        self.plan["automated_collection"] = True
        def crashed(ready):
            def done():
                ready()
                os._exit(7)
            run(self.db, self.plan, clock=lambda: self.at, ready=done)
        self.wait_for_exit(launch(crashed), 7)
        self.assertEqual(schedule_status(self.db)["state"], "unknown")
        with self.assertRaises(ValueError):
            request_stop(self.db)

    def test_notice_auto_cannot_attach_to_other_modes_or_a_revoked_generation(self):
        parser = ArgumentParser()
        scheduler.arguments(parser.add_subparsers())
        argv = ["schedule", "profile.json", "--notice-auto", "window.json"]
        args = parser.parse_args(argv)
        self.assertEqual(args.notice_auto, Path("window.json"))
        for option in ("--once", "--stop", "--background", "--preview-10d=x",
                       "--request-preview-10d", "--import-dump"):
            with self.subTest(option=option), patch("sys.stderr"), self.assertRaises(SystemExit):
                parser.parse_args(argv + [option] + (["daily-k-10d", "x"] if option == "--import-dump" else []))
        with patch("tianshu.notice_cli.authorize_window") as window:
            for options in (dict(once=True), dict(ready=lambda: None), dict(current=lambda: False),
                            dict(current=None), dict(stop=self.stopped())):
                with self.subTest(options=options), self.assertRaises(ValueError):
                    run(self.db, self.plan, clock=lambda: self.at, notice_auto=args.notice_auto,
                        **({"current": lambda: True} | options))
            run(self.db, self.plan, once=True, clock=lambda: self.at)
            window.assert_not_called()

    @staticmethod
    def stopped():
        done = Event()
        done.set()
        return done

    def test_event_outage_ends_only_the_window_without_renewal_after_retry(self):
        sub, stop, calls = Subscription(), Event(), []
        self.at = sub.now
        plan = self.plan
        plan.update(events=sub.plan["events"], valid_from="2026-07-06T07:00:00+08:00",
                    valid_until=sub.plan["valid_until"])
        plan["sources"].extend(sub.plan["sources"])
        plan["routes"]["events"] = endpoint("http://127.0.0.1:1/events", "unit-notices", "unit-origin")
        Reader(self.db, plan, lambda: self.at)
        replies = iter(["partial", "waiting", "events", "timeout", "events"])

        @contextmanager
        def window(db, path, plan, clock, active, *, fresh):
            self.assertTrue(active())
            self.assertFalse(fresh())
            yield lambda: calls.append("notify" if fresh() else "late")
            self.assertFalse(active())

        def cycle(*args):
            reply = next(replies)
            calls.append(reply)
            return dict(state="waiting", events=dict(state=reply, at=self.at.isoformat(),
                                                      next=(self.at + timedelta(seconds=60)).isoformat()))

        def advance(seconds):
            self.at += timedelta(seconds=seconds)
            if len(calls) >= 6:
                stop.set()

        with (patch.object(stop, "wait", advance), patch("tianshu.notice_cli.authorize_window", window),
              patch.object(scheduler, "_cycle", cycle)):
            run(self.db, plan, stop=stop, current=lambda: True, clock=lambda: self.at,
                notice_auto=Path("window.json"))
        self.assertEqual(calls, ["partial", "waiting", "events", "notify", "timeout", "events"])

    def test_recovery_during_request_rejects_reply_until_new_approval(self):
        replies, calls = {}, []
        plan, packets, at = inputs(self.enterContext(feeds(replies, calls)))
        profile = self.db.with_suffix(".json")
        profile.touch(mode=0o600)
        profile.write_text(json.dumps(plan))
        args = SimpleNamespace(db=self.db, profile=profile, stop=False, once=True,
                               background=False, required_bytes=None)
        first, replacement = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        recovery = owner.initialize(self.db, first, at)

        def during_request(query):
            owner.recover(self.db, recovery, replacement, at)
            return packets["context"]

        replies.update(packets, context=during_request)
        with (patch("tianshu.owner_cli.read_secret", side_effect=[first, replacement]),
              patch("tianshu.scheduler.datetime", wraps=datetime) as clock,
              patch("tianshu.scheduler.print") as output):
            clock.now.return_value = at
            scheduler.execute(args)
            self.assertEqual([key for key, _ in calls], ["context"])
            self.assertFalse(self.db.exists())
            replies.update(packets)
            clock.now.return_value = at + timedelta(seconds=plan["retry_seconds"])
            scheduler.execute(args)
        self.assertEqual([key for key, _ in calls], ["context", "context", "daily", "reference"])
        self.assertEqual([json.loads(item.args[0])["close"]["state"] for item in output.call_args_list],
                         ["rejected", "new"])

    def test_status_follows_missing_close_inputs_and_clears_on_completion(self):
        replies, calls, states, stop = {}, [], [], Event()
        url = self.enterContext(feeds(replies, calls))
        plan, packets, self.at = inputs(url)
        keys = ("context", "daily", "reference")
        replies.update(dict.fromkeys(keys, 503))

        def advance(seconds):
            current = schedule_status(self.db)
            self.assertNotIn("private-", json.dumps(current))
            self.assertNotIn(url, json.dumps(current))
            job = current["jobs"]["close"]
            if len(states) == len(keys):
                self.assertEqual(job["state"], "new")
                self.assertNotIn("stage", job)
                stop.set()
                return
            key = keys[len(states)]
            self.assertEqual((job["state"], job["stage"]), ("unavailable", key))
            states.append(job["stage"])
            replies[key] = packets[key]
            self.at += timedelta(seconds=seconds)

        with patch.object(stop, "wait", advance):
            run(self.db, plan, stop=stop, clock=lambda: self.at)
        self.assertEqual(states, list(keys))
        self.assertEqual([key for key, _ in calls], [k for k in keys for _ in range(2)])

    def test_waiting_and_space_shortage_expose_the_actual_pause(self):
        states, stop = [], Event()

        def advance(seconds):
            states.append(schedule_status(self.db))
            self.at += timedelta(seconds=seconds)
            if len(states) == 2:
                stop.set()

        with patch.object(stop, "wait", advance), patch("tianshu.scheduler.capacity",
                side_effect=[{"enough": True}, {"enough": False}]):
            run(self.db, self.plan, stop=stop, required_bytes=1, clock=lambda: self.at)
        self.assertEqual([s["condition"] for s in states], ["waiting", "capacity"])
        self.assertIsNone(schedule_status(self.db)["condition"])
        self.assertFalse(self.db.exists())

    def test_sunday_midnight_does_not_skip_monday(self):
        self.at = datetime.fromisoformat("2026-07-05T23:59:59.999999+08:00")
        self.plan.update(valid_from="2026-07-05T17:00:00+08:00", valid_until="2026-07-08T00:00:00+08:00")
        seen, stop = [], Event()

        def receive(item):
            seen.append(item["state"])
            self.at += timedelta(microseconds=2)
            if len(seen) == 2:
                stop.set()

        with patch.object(stop, "wait", side_effect=AssertionError("skipped trading day")):
            run(self.db, self.plan, clock=lambda: self.at, report=receive, stop=stop)
        self.assertEqual(seen, ["closed", "waiting"])

    def test_late_event_response_is_rejected_but_cadence_survives_midnight(self):
        calls, replies = [], {}
        url = self.enterContext(feeds(replies, calls))
        daily(self.db, "2026-07-06")
        src = Subscription()
        self.at = src.now.replace(hour=23, minute=59, second=58)
        plan, _, _ = inputs(url)
        plan.update(events=src.plan["events"] | dict(start_at="00:00", end_at="23:59:59"),
                    valid_from="2026-07-06T07:00:00+08:00", valid_until=src.plan["valid_until"])
        plan["sources"].extend(src.plan["sources"])
        plan["routes"]["events"] = endpoint(url+"events", "unit-notices", "unit-origin") | dict(min_interval_ms=30000)

        def delayed(query):
            self.at += timedelta(seconds=2)
            return dict(batch_id="test-only", source="unit-notices", upstream="unit-origin", after=0, events=[])

        replies["events"] = delayed
        stop, seen = Event(), []

        def receive(result):
            seen.append(result["state"])
            if len(seen) == 2:
                stop.set()

        with patch.object(stop, "wait", side_effect=AssertionError("missed rollover")):
            run(self.db, plan, clock=lambda: self.at, report=receive, stop=stop)
        self.assertEqual(seen, ["rollover", "waiting"])
        self.assertEqual([k for k, _ in calls], ["events"])
        reader = Reader(self.db, plan, lambda: self.at)
        self.assertEqual(reader.state["jobs"]["events"]["state"], "rejected")
        with self.assertRaises(ConnectionRefusedError):
            reader.request("events", "daily")
        self.assertEqual(len(calls), 1)
