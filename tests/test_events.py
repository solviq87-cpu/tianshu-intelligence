"""Fictitious announcements and isolated local archives, never a transport."""

from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.test_workbench import fixture
from tianshu.archive import _transaction, backup, list_runs, save
from tianshu.events import event_holds, ingest_events, public_events
from tianshu.pipeline import analyze
from tianshu.web import public_runs


def event_fixture(run):
    """Construct one test-only event and its fictitious local scope."""
    stock = run["rows"][0]
    stamp = datetime.fromisoformat(run["as_of"])
    scope = {key: run[key] for key in ("mode", "trade_date", "batch_id")}
    event = dict(event_id="item-1", previous_id=None, action="publish",
                 entity_id=stock["entity_id"], sector=stock["sector"], source="unit-notices",
                 kind="official", title="合成公告：重大风险提示", url="https://issuer.example.invalid/notices/01",
                 published_at=stamp.isoformat(), received_time=(stamp + timedelta(seconds=1)).isoformat(),
                 known_at=(stamp + timedelta(seconds=2)).isoformat(), category="公告",
                 importance="major", impact="risk", basis="合成主体与证券代码均已核对",
                 evidence_ref="private-document")
    permit = dict(scope, sources=["unit-notices", "unit-press"], official_sources=["unit-notices"],
                  local_analysis_and_archive=True, valid_until=(max(stamp, datetime.now(stamp.tzinfo)) + timedelta(days=1)).isoformat(),
                  evidence_ref="private-authorization")
    return dict(scope, events=[event]), permit


def revision(event, key, action, impact, title):
    published = datetime.fromisoformat(event["known_at"]) + timedelta(seconds=1)
    return event | dict(event_id=key, previous_id=event["event_id"], action=action, title=title,
                        impact=impact, published_at=published.isoformat(), evidence_ref="private-" + key,
                        received_time=(published + timedelta(seconds=1)).isoformat(),
                        known_at=(published + timedelta(seconds=2)).isoformat())


class EventTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "archive.sqlite"
        data, ref, permit = fixture("daily")
        self.now = datetime.fromisoformat(ref["as_of"]) + timedelta(minutes=1)
        self.run = analyze(data, ref, self.now, permit)
        self.signal = self.run["rows"][0]["signal_id"]
        save(self.db, self.run, self.now)
        self.batch, self.permit = event_fixture(self.run)
        self.first = self.batch["events"][0]
        self.changes = []

    def ingest(self, *events):
        return ingest_events(self.db, self.batch | {"events": list(events)}, self.permit, self.now,
                             on_change=lambda con, signal, kind, *rest: self.changes.append((signal, kind)))

    def holds(self):
        with _transaction(self.db, self.now) as (con, _):
            return event_holds(con, self.now)

    def test_quote_hint_is_not_an_official_issuer_or_original_document(self):
        self.permit["sources"].append("AShareAPI")
        self.permit["official_sources"].append("AShareAPI")
        for fields in (dict(source="AShareAPI"), dict(url="https://api.tickflow.org/example")):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, "仅供观察"):
                self.ingest(self.first | fields)
            self.assertFalse(self.holds())
            self.assertFalse(public_events(self.db, self.now, False))
        self.ingest(self.first)
        self.assertEqual(self.holds(), {self.signal: "block"})

    def test_history_correction_withdrawal_and_explicit_release(self):
        before = list_runs(self.db, self.now)
        self.assertEqual(self.ingest(self.first), 1)
        self.assertEqual(self.ingest(self.first), 0)
        self.assertEqual(self.holds(), {self.signal: "block"})
        initial = self.now
        self.now += timedelta(minutes=1)
        correction = revision(self.first, "item-2", "correct", "catalyst", "合成更正")
        withdrawal = revision(correction, "item-3", "withdraw", "unknown", "合成撤回")
        self.assertEqual(self.ingest(correction, withdrawal), 2)
        self.assertEqual(self.holds(), {self.signal: "block"})
        original, = public_events(self.db, initial, False)
        self.assertTrue(original["current"])
        self.assertNotIn("private-", json.dumps(original))
        resolved = revision(withdrawal, "item-4", "resolve", "resolved", "合成官方确认解除")
        with self.assertRaises(ValueError):
            self.ingest(resolved | {"evidence_ref": self.first["evidence_ref"]})
        self.ingest(resolved)
        self.assertEqual(self.holds(), {})
        self.assertEqual([x[1] for x in self.changes], ["risk", "correction", "withdrawal", "recovery"])
        events = public_events(self.db, self.now, False)
        self.assertEqual([e["current"] for e in events], [True, False, False, False])
        self.assertEqual({e["root_id"] for e in events}, {"item-1"})
        self.assertEqual(before, list_runs(self.db, self.now))
        copy = self.db.with_name("copy.sqlite")
        backup(self.db, copy)
        self.assertEqual(events, public_events(copy, self.now, False))

    def test_reports_and_multiple_independent_risks_never_override_a_block(self):
        rumor = self.first | dict(event_id="press", source="unit-press", kind="rumor",
                                  url="https://news.example.invalid/item")
        self.ingest(rumor)
        self.assertEqual(self.holds(), {self.signal: "review"})
        other = self.first | dict(event_id="other", url="https://issuer.example.invalid/notices/02")
        self.ingest(self.first, other)
        resolved = revision(self.first, "resolved", "resolve", "resolved", "合成官方确认解除")
        for patch in ({"kind": "report"}, {"source": "unit-press"}, {"impact": "unknown"},
                      {"url": rumor["url"]}, {"previous_id": "press"},
                      {"published_at": self.first["published_at"]}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                self.ingest(resolved | patch)
        self.ingest(resolved)
        self.assertEqual(self.holds(), {self.signal: "block"})
        self.assertNotIn("recovery", [x[1] for x in self.changes])
        with self.assertRaises(ValueError):
            self.ingest(resolved | {"event_id": "fork"})

    def test_rollback_does_not_downgrade_the_visible_official_block(self):
        from tests.test_tracking import tracking_fixture
        from tianshu.review import public_reviews
        from tianshu.tracking import public_tracking, save_tracking

        before = self.now - timedelta(seconds=1)
        save_tracking(self.db, tracking_fixture(self.run), before)
        ingest_events(self.db, self.batch, self.permit, self.now)
        later = self.now + timedelta(minutes=1)
        release = revision(self.first, "clear", "resolve", "resolved", "尚不可见的正式解除")
        ingest_events(self.db, self.batch | {"events": [release]}, self.permit, later)
        self.assertNotIn("event_hold", public_runs(self.db, later, False)[0]["rows"][0])
        original, = public_events(self.db, self.now, False)
        row = public_runs(self.db, self.now, False)[0]["rows"][0]
        self.assertEqual((original["hold"], row["status"], row["event_hold"]), ("block", "blocked", "block"))
        self.assertEqual(public_tracking(self.db, self.now, False)["items"][0]["hold"], "block")
        self.assertEqual(public_reviews(self.db, self.now, False)[0]["rows"][0]["event_hold"], "block")
        self.assertNotIn(release["title"], json.dumps(row, ensure_ascii=False))
        # A rollback before the first import must not reopen the selection either.
        self.assertEqual(public_events(self.db, before, False), [])
        self.assertEqual(public_runs(self.db, before, False)[0]["rows"][0]["event_hold"], "review")
        self.assertEqual(public_tracking(self.db, before, False)["items"][0]["hold"], "review")

    def test_integrity_permissions_and_atomicity(self):
        for patch in ({"source": "unlisted"}, {"source": "unit-press"}, {"url": "javascript:alert(1)"},
                      {"url": "https://issuer.example.invalid/1?secret=x"}, {"sector": "其他板块"},
                      {"entity_id": "SH:stock:990099"}, {"title": "未核实"},
                      {"known_at": self.first["published_at"]}, {"known_at": self.permit["valid_until"]}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                self.ingest(self.first | patch)
        for patch in ({"trade_date": "2020-01-01"}, {"local_analysis_and_archive": False},
                      {"valid_until": self.now.isoformat()}, {"official_sources": []}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                ingest_events(self.db, self.batch, self.permit | patch, self.now)
        for patch in ({"event_id": "duplicate"}, {"impact": "unknown"}):
            with self.assertRaises(ValueError):
                self.ingest(self.first, self.first | patch)
        self.assertEqual(public_events(self.db, self.now, False), [])

    def test_risk_overlay_keeps_the_decision_and_survives_the_next_day(self):
        self.ingest(self.first)
        row = public_runs(self.db, self.now, False)[0]["rows"][0]
        self.assertEqual((row["original_status"], row["status"], row["notification"]),
                         ("eligible", "blocked", "风险拦截"))
        self.assertEqual(row["price"], self.run["rows"][0]["price"])
        self.assertNotIn("private-", json.dumps(row))
        self.assertEqual(list_runs(self.db, self.now)[0]["rows"][0]["status"], "eligible")
        self.now += timedelta(days=1)
        data, ref, permit = fixture("daily", day="2020-01-03")
        save(self.db, analyze(data, ref, self.now, permit), self.now)
        next_row = public_runs(self.db, self.now, False)[0]["rows"][0]
        self.assertEqual(next_row["event_hold"], "block")
        self.permit["valid_until"] = (self.now + timedelta(hours=1)).isoformat()
        self.ingest(revision(self.first, "resolved", "resolve", "resolved", "新的解除依据"))
        next_row = public_runs(self.db, self.now, False)[0]["rows"][0]
        self.assertNotIn("event_hold", next_row)

    def test_mode_isolation_and_no_new_opportunity(self):
        for mode in ("synthetic", "historical"):
            data, ref, rights = fixture(mode)
            if mode == "synthetic":
                ref["source"] = data["observations"][0]["source"] = "synthetic"
            run = analyze(data, ref, self.now, rights)
            save(self.db, run, self.now)
            data, permit = event_fixture(run)
            data["events"][0]["impact"] = "catalyst"
            ingest_events(self.db, data, permit, self.now, on_change=lambda *args: self.fail())
        self.assertEqual([e["mode"] for e in public_events(self.db, self.now, False)], ["historical"])
        self.assertEqual([e["mode"] for e in public_events(self.db, self.now, True)], ["synthetic"])
        self.assertEqual(self.holds(), {})
        self.ingest(self.first | {"impact": "catalyst"})
        self.assertEqual(self.changes, [])
