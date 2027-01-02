"""Isolated event subscription, local decision archive and real risk overlays."""

from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_events import event_fixture, revision
from tests.test_workbench import fixture
from tianshu.archive import _utc, backup, save
from tianshu.auto_events import collect_events, next_events
from tianshu.events import public_events
from tianshu.notice_queue import capture_official
from tianshu.operations import _read
from tianshu.pipeline import analyze
from tianshu.web import public_runs


def daily(db, day):
    data, reference, permit = fixture("daily", day=day)
    now = datetime.fromisoformat(reference["as_of"])
    run = analyze(data, reference, now, permit)
    save(db, run, now)
    return run


def wire(event):
    return {k: v for k, v in event.items() if k not in ("received_time", "known_at")}


class Subscription:
    def __init__(self):
        self.now = datetime.fromisoformat("2026-07-07T08:10:00+08:00")
        route = dict(url="https://news.example.invalid/archive", source="unit-notices", upstream="unit-origin")
        self.plan = dict(sources=["unit-notices", "unit-origin"], batch_id="test-only",
                         evidence_ref="private-basis", local_analysis_and_archive=True,
                         valid_until="2026-07-10T00:00:00+08:00", routes={"events": route},
                         events=dict(official_sources=["unit-notices"], start_date="2026-07-06",
                                     start_at="08:00", end_at="22:00", interval_seconds=60))
        self.state = {"jobs": {}}
        self.calls, self.saved, self.items = [], [], []
        self.patch = {}

    def checked_time(self):
        if self.now >= datetime.fromisoformat(self.plan["valid_until"]):
            raise ValueError("过期")
        return self.now

    def request(self, kind, mode, **query):
        self.calls.append((kind, mode, query))
        return (dict(batch_id="test-only", source="unit-notices", upstream="unit-origin",
                     after=query["after"], events=self.items) | self.patch, self.now, b"")

    def save(self):
        self.saved.append(self.state["event_cursor"].copy())


class AutomaticEvents(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "observations.sqlite"
        self.source = Subscription()
        self.first = event_fixture(daily(self.db, "2026-07-06"))[0]["events"][0]

    def collect(self, *events):
        self.source.items = [wire(e) for e in events]
        return collect_events(self.source, self.db, 0)

    def test_independent_news_never_repolled_after_event_commit(self):
        from unittest.mock import patch
        self.source.plan["events"]["market_observation"] = True
        self.source.items = [wire(self.first)]
        with patch("tianshu.market_news.poll") as poll:
            result = collect_events(self.source,self.db,0,independent=True)
            self.assertEqual(result["accepted"],1)
            poll.assert_not_called()

    def test_overnight_hold_and_cross_day_corrections_keep_original_receipt(self):
        reader = self.source
        job = self.collect(self.first)
        self.assertEqual(job["accepted"], 1)
        self.assertEqual(reader.calls, [("events", "daily", dict(start_date="2026-07-06", after=0))])
        initial = _utc(reader.now)
        reader.state["jobs"]["events"] = job
        self.assertEqual(self.collect()["state"], "waiting")
        self.assertEqual(len(reader.calls), 1)
        reader.now = datetime.fromisoformat("2026-07-07T15:09:00+08:00")
        daily(self.db, "2026-07-07")
        self.assertEqual(self.collect()["accepted"], 0)
        self.assertEqual(public_runs(self.db, reader.now, False)[0]["rows"][0]["event_hold"], "block")
        correction = revision(self.first, "update", "correct", "unknown", "补充核对")
        self.assertEqual(self.collect(correction)["accepted"], 1)
        self.assertEqual(public_runs(self.db, reader.now, False)[0]["rows"][0]["event_hold"], "block")
        reader.now += timedelta(minutes=1)
        released = revision(correction, "clear", "resolve", "resolved", "正式解除")
        self.assertEqual(self.collect(released)["accepted"], 1)
        self.assertNotIn("event_hold", public_runs(self.db, reader.now, False)[0]["rows"][0])
        rows = public_events(self.db, reader.now, False)
        self.assertEqual({r["trade_date"] for r in rows}, {"2026-07-06"})
        self.assertEqual(rows[-1]["received_time"], initial)
        self.assertEqual([c[2]["after"] for c in reader.calls], [0, 1, 1, 2])
        self.assertEqual(reader.saved[-1]["offset"], 3)

    def test_restart_between_commit_and_cursor_save_skips_only_exact_replays(self):
        reader = self.source
        old = self.db.with_suffix(".before")
        backup(self.db, old)
        with patch.object(reader, "save", side_effect=OSError), self.assertRaises(OSError):
            self.collect(self.first)
        before = public_events(self.db, reader.now, False)
        self.assertEqual(len(before), 1)
        self.assertNotIn("event_cursor", reader.state)
        reader.now += timedelta(hours=1)
        self.assertEqual(self.collect(self.first)["reused"], 1)
        self.assertEqual(public_events(self.db, reader.now, False), before)
        with self.assertRaises(ValueError):
            self.collect(self.first | dict(impact="unknown"))
        self.assertEqual(reader.saved[-1]["offset"], 1)
        self.assertEqual(public_events(self.db, reader.now, False), before)
        reader.plan["routes"]["events"]["url"] += "/new"
        self.collect(self.first)
        self.assertEqual(reader.calls[-1][2]["after"], 0)
        old.replace(self.db)
        requests = len(reader.calls)
        with self.assertRaisesRegex(ValueError, "游标"):
            self.collect()
        self.assertEqual(len(reader.calls), requests)

    def test_one_page_keeps_interleaved_days_and_rolls_back_partial_risk_changes(self):
        reader = self.source
        self.collect(self.first)
        reader.now = datetime.fromisoformat("2026-07-07T15:09:00+08:00")
        today = event_fixture(daily(self.db, "2026-07-07"))[0]["events"][0] | dict(event_id="today")
        old = revision(self.first, "old-fix", "correct", "risk", "前日更正")
        new = revision(today, "today-fix", "correct", "risk", "当日更正")

        def stored():
            with _read(self.db) as con:
                return [con.execute("SELECT * FROM " + table + " ORDER BY rowid").fetchall()
                        for table in ("news_events", "notice_events", "notice_jobs")]

        first = stored()
        with self.assertRaisesRegex(ValueError, "板块"):
            self.collect(today, old | dict(sector="其他"))
        self.assertEqual((stored(), reader.state["event_cursor"]["offset"]), (first, 1))
        result = self.collect(today, old, new)
        self.assertEqual((result["accepted"], reader.saved[-1]["offset"]), (3, 4))
        events = public_events(self.db, reader.now, False)
        self.assertEqual([(e["event_id"], e["trade_date"]) for e in reversed(events)],
                         [("item-1", "2026-07-06"), ("today", "2026-07-07"),
                          ("old-fix", "2026-07-06"), ("today-fix", "2026-07-07")])

    def test_permission_and_poll_window_must_still_hold_at_commit(self):
        reader = self.source
        start = reader.now
        for field, stop in (("permission", start.replace(hour=9)), ("window", start.replace(hour=22))):
            reader.now = start
            reader.plan["valid_until"] = (stop if field == "permission" else stop + timedelta(days=1)).isoformat()

            def late(*args):
                capture_official(*args)
                reader.now = stop

            with self.subTest(field), patch("tianshu.notice_queue.capture_official", late):
                with self.assertRaises(ValueError):
                    self.collect(self.first)
                self.assertFalse(public_events(self.db, start, False))
                self.assertNotIn("event_cursor", reader.state)

    def test_unrelated_documents_unknown_chains_and_changed_responses_do_not_move_cursor(self):
        reader = self.source
        for patch in ({"source": "other"}, {"upstream": "other"}, {"batch_id": "other"},
                      {"after": True}, {"after": 2}, {"events": [self.first]}):
            reader.patch = patch
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                self.collect(self.first)
        reader.patch = {}
        for bad in (dict(entity_id="SH:stock:609999"), dict(source="unit-origin"), dict(sector="其他"),
                    dict(previous_id="unknown", action="correct"), dict(published_at="2026-07-08T20:00:00Z")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.collect(self.first, self.first | dict(event_id="new") | bad)
        self.assertFalse(public_events(self.db, reader.now, False))
        self.assertNotIn("event_cursor", reader.state)
        reader.plan["events"]["official_sources"] = []
        with self.assertRaises(ValueError):
            self.collect(self.first)

    def test_channel_requires_scope_window_and_valid_permit_before_request(self):
        reader = self.source
        now = reader.now
        reader.now = now.replace(hour=7)
        self.assertEqual(next_events(reader.plan, reader.now, {}), now.replace(minute=0))
        self.assertEqual(self.collect()["state"], "waiting")
        reader.now = now.replace(hour=22)
        self.assertEqual(next_events(reader.plan, reader.now, {}), now.replace(minute=0) + timedelta(days=1))
        self.assertEqual(self.collect()["state"], "waiting")
        reader.now = now
        self.assertEqual(collect_events(reader, self.db.with_name("other.sqlite"), 0)["state"], "partial")
        reader.plan["events"]["official_sources"] = ["unit-origin"]
        with self.assertRaises(ValueError):
            self.collect(self.first)
        reader.plan["events"]["official_sources"] = ["unit-notices"]
        reader.plan["valid_until"] = now.isoformat()
        with self.assertRaises(ValueError):
            self.collect(self.first)
        self.assertFalse(reader.calls)

class ScheduledEvents(TestCase):
    def test_independent_wake_and_cursor_survive_day_change_without_requesting_quotes(self):
        from tests.test_collection import feeds, endpoint, inputs
        from tianshu.scheduler import run
        db = Path(self.enterContext(TemporaryDirectory())) / "before.sqlite"
        event = event_fixture(daily(db, "2026-07-06"))[0]["events"][0]
        events = [wire(event), wire(revision(event, "fix", "correct", "risk", "更正原文"))]
        calls, canned = [], {}
        url = self.enterContext(feeds(canned, calls))
        plan, _, _ = inputs(url)
        src = Subscription()
        plan.update(events=src.plan["events"], valid_from="2026-07-06T07:00:00+08:00",
                    valid_until=src.plan["valid_until"])
        plan["sources"].extend(src.plan["sources"])
        plan["routes"]["events"] = endpoint(url+"events", "unit-notices", "unit-origin")

        def page(query):
            offset = int(query["after"][0])
            return dict(batch_id="test-only",source="unit-notices",upstream="unit-origin",
                        after=offset, events=events[offset:offset+1])

        canned["events"] = page
        for offset in range(2):
            result = run(db, plan, once=True, clock=src.checked_time)
            self.assertEqual(result["events"]["accepted"], 1)
            self.assertEqual(result["state"], "waiting")
            self.assertEqual(public_runs(db, src.now, False)[0]["rows"][0]["event_hold"], "block")
            run(db, plan, once=True, clock=src.checked_time)
            src.now += timedelta(days=1)
        self.assertEqual([(k,q["after"]) for k,q in calls], [("events", ["0"]), ("events", ["1"])])
        self.assertEqual(len(public_events(db, src.now, False)), 2)
