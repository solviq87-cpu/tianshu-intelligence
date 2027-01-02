"""Archive-to-desk regression with isolated daily records, never live claims."""
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from tests.test_events import event_fixture
from tests.test_review import with_next
from tianshu.archive import save
from tianshu.events import ingest_events
from tianshu.pipeline import analyze
from tianshu.review import review_window, public_reviews


class ReviewWindow(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "desk.sqlite"

    def test_daily_contract_and_late_news(self):
        data, ref, permit, now = with_next(sealed=True)
        run = analyze(data, ref, now, permit)
        save(self.db, run, now)
        report, = review_window(self.db, now, False, None)
        self.assertEqual(report, public_reviews(self.db, now, False)[0])
        self.assertEqual([report["market"][k] for k in ("up", "down", "flat")], [1, 0, 0])
        self.assertNotIn("board", report["rows"][0])
        self.assertEqual(review_window(self.db, now, True, None), [])
        packet, permission = event_fixture(run)
        later = now + timedelta(minutes=1)
        ingest_events(self.db, packet, permission, later)
        after, = review_window(self.db, later, False, None)
        event, = after["rows"][0]["related_events"]
        self.assertEqual(event["available"], "原判后入档")
        self.assertNotIn("evidence_ref", event)
        self.assertNotIn("related_events", public_reviews(self.db, later, False)[0]["rows"][0])

    def test_explicit_unlimited_not_missing(self):
        data, ref, permit, now = with_next(sealed=True)
        payload = data["evidence"][0]["bar"]["payload"]
        payload["no_price_limit"] = True
        with self.assertRaises(ValueError):
            analyze(data, ref, now, permit)
        for field in ("upper_limit", "lower_limit", "limit_pct"):
            del payload[field]
        save(self.db, analyze(data, ref, now, permit), now)
        report, = review_window(self.db, now, False, None)
        self.assertTrue(report["rows"][0]["no_price_limit"])
        self.assertNotIn("limit_state", report["rows"][0])
        self.assertEqual(report["coverage"]["limit_proved"], 0)

    def test_select_batch(self):
        for mode in ("historical", "daily"):
            data, ref, permit, now = with_next(mode)
            save(self.db, analyze(data, ref, now, permit), now)
        first, other = review_window(self.db, now, False, None)
        self.assertEqual(first["mode"], "daily")
        self.assertNotIn("rows", other)
        catalog, older = review_window(self.db, now, False, [other[k] for k in ("trade_date", "mode", "batch_id")])
        self.assertNotIn("rows", catalog)
        self.assertEqual(older["mode"], "historical")
        self.assertTrue(older["rows"])
