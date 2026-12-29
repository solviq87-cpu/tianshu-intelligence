"""Later quotes use virtual times and fictitious securities, never a provider."""
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.test_session import DAY, A, ts
from tests.test_session_selection import screen_fixture, save_close, close_inputs
from tianshu.archive import list_runs, save
from tianshu.pipeline import analyze
from tianshu.pool_archive import _previous
from tianshu.price_progress import read_progress
from tianshu.session_store import ingest_session


class PriceProgressTests(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "prices.sqlite"
        self.day = _previous(DAY)
        self.start = save_close(self.db, self.day)
        self.row, self.other = list_runs(self.db, self.start)[0]["rows"]
        self.ids = self.row["signal_id"], self.row["snapshot_id"]

    def view(self, now):
        return read_progress(self.db, now, False, *self.ids)

    def test_from_pick_to_trade_then_close_without_changing_original(self):
        snapshot, permit, now = screen_fixture()
        ingest_session(self.db, snapshot, permit, now)
        self.assertIsNone(read_progress(self.db, now, True, *self.ids))
        self.assertIsNone(read_progress(self.db, now, False, self.ids[0], self.other["snapshot_id"]))
        result = self.view(now)
        self.assertNotIn("private-", json.dumps(result))
        price = result["observation"]
        self.assertEqual((result["picked"], price["price"], price["change_pct"]), ("10", "10.4", "+4.00"))
        self.assertTrue(price["timely"])
        self.assertFalse(self.view(now + timedelta(seconds=6))["observation"]["timely"])
        with self.assertRaises(ValueError):
            save_close(self.db, DAY, 1)
        close = save_close(self.db)
        self.assertIsNone(self.view(close)["observation"])
        close = save_close(self.db, "2026-07-08", 1)
        final = self.view(close)
        self.assertIsNone(final["observation"])
        self.assertEqual(final["close"]["price"], "10")
        self.assertIsNone(final["close"]["change_pct"])
        self.assertIn("前收", final["close"]["unavailable"])
        self.assertEqual(list_runs(self.db, close)[-1]["rows"][0]["price"], result["picked"])

    def test_separate_dates_no_backfill_across_a_gap_or_reference_break(self):
        now = save_close(self.db)
        self.assertEqual(self.view(now)["close"]["change_pct"], "+0.00")
        earlier = self.view(self.start)
        self.assertIsNone(earlier["close"] or earlier["observation"])
        later = save_close(self.db, "2026-07-09")
        item = self.view(later)["close"]
        self.assertIsNone(item["change_pct"])
        self.assertIn("记录不全", item["unavailable"])

    def test_a_later_historical_close_cannot_replace_daily_observations(self):
        data, ref, permit = close_inputs()
        data["mode"] = permit["mode"] = "historical"
        now = datetime.fromisoformat(ref["as_of"])
        save(self.db, analyze(data, ref, now, permit), now)
        self.assertIsNone(self.view(now)["close"])
        data, ref, permit = close_inputs()
        data["evidence"][0]["name"] = permit["master"]["securities"][A]["name"] = "合成更名"
        save(self.db, analyze(data, ref, now, permit), now)
        latest = self.view(now)
        self.assertIsNone(latest["close"])
        self.assertIn("名称变化", latest["session_note"])

    def test_known_corporate_event_suppresses_raw_comparison_even_with_equal_closes(self):
        data, ref, permit = close_inputs()
        stock = data["evidence"][0]
        bar = stock["bar"]
        metadata = {k: bar["payload"][k] for k in ("entity_id", "batch_id", "trade_date", "known_at", "upstream")}
        stock["adjustment"] = dict(bar, payload=dict(metadata, method="cumulative_ratio",
            evidence_ref="private-action", factor=Decimal("1.05"), base_date=self.day,
            previous_trade_date=self.day, covered_through=DAY, action="dividend", reference_close_cny=10))
        end = datetime.fromisoformat(ref["as_of"])
        save(self.db, analyze(data, ref, end, permit), end)
        point = self.view(end)["close"]
        self.assertEqual(point["day_pct"], "+0.00")
        self.assertIsNone(point["change_pct"])
        self.assertIn("权益变动", point["unavailable"])

    def test_quarantined_quotes_and_halts_are_not_silent_prices(self):
        for cause in ("冲突", "暂停", "过期"):
            snapshot, permit, now = screen_fixture()
            snapshot.pop("screen")
            if cause == "冲突":
                other = deepcopy(snapshot["observations"][0])
                other["payload"]["price_cny_unadjusted"] = Decimal("10.3")
                snapshot["observations"].append(other)
            elif cause == "暂停":
                permit["master"]["securities"][A]["trade_status"] = "halted"
            else:
                snapshot["observations"][0]["payload"]["valid_until"] = ts("10:00:00")
            with self.subTest(cause=cause):
                db = self.db.with_name(cause + ".db")
                save_close(db, self.day)
                ingest_session(db, snapshot, permit, now)
                result = read_progress(db, now, False, *self.ids)
                self.assertIsNone(result["observation"])
                self.assertIn(cause, result["session_note"])
