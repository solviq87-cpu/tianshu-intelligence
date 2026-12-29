"""Compare focused archive reads to the original projections on fictional inputs."""

from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tianshu import chart_reader
from tianshu.archive import backup, save
from tianshu.operations import verify_archive
from tianshu.chart_evidence import chart_series
from tianshu.events import ingest_events
from tianshu.pipeline import analyze
from tianshu.rotation import rotation
from tianshu.web import public_runs
from tests.test_events import event_fixture
from tests.test_rotation import combined_fixture
from tests.test_workbench import fixture


def _batch(day, previous):
    data, ref, scope = json.loads(json.dumps(combined_fixture()).replace("2020-01-02", day))
    stock, = data["evidence"]
    identity = stock["entity_id"]
    if previous:
        ref["reference_closes"][identity] = data["observations"][0]["payload"]["reference_close_cny"] = 102
        stock["adjustment"]["payload"].update(previous_trade_date=previous, reference_close_cny=102,
                                             base_date="2020-01-02")
        data["market"]["rotation"]["payload"]["previous_trade_date"] = previous
    else:
        event = dict(entity_id=identity, published_at=ref["session_close"], known_at=ref["as_of"])
        stock["announcements"]["items"] = [dict(event, blocked=True, title="当时已知的风险"),
                                            dict(event, blocked=False, title="private-unrelated")]
    # The second name affects the sector comparison but not the first name's
    # history. It has its own identity and a different return.
    other = "SZ:stock:990100"
    prices = ref["closes"], ref["reference_closes"]
    prices[0][other], prices[1][other] = 99, 100
    securities = scope["master"]["securities"]
    securities[other] = securities[identity]
    quote = data["observations"][0]
    data["observations"].append(quote | dict(entity_id=other, payload=quote["payload"] |
                                    dict(entity_id=other, close_cny_unadjusted=99, reference_close_cny=100)))
    peer = fixture(day=day)[0]["evidence"][0]
    data["evidence"].append(peer | dict(entity_id=other))
    return analyze(data, ref, datetime.fromisoformat(ref["as_of"]), scope)


class ChartReaderTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "example.sqlite"
        self.now = datetime.fromisoformat("2020-01-07T15:30:00+08:00")

    def test_only_selected_batch_is_expanded_and_catalogue_entries_cannot_supply_signals(self):
        for day, previous in (("2020-01-02", None), ("2020-01-03", "2020-01-02")):
            save(self.db, _batch(day, previous), self.now)
        complete = public_runs(self.db, self.now, False)
        first = public_runs(self.db, self.now, False, focus="latest")
        self.assertEqual(first[0]["rows"], complete[0]["rows"])
        self.assertEqual(first[1].keys(), {"mode", "trade_date", "as_of", "batch_ref", "catalog_only"})
        second = public_runs(self.db, self.now, False, focus=first[1]["batch_ref"])
        self.assertEqual(second[1]["rows"], complete[1]["rows"])
        self.assertNotIn("rows", second[0])
        with self.assertRaises(ValueError):
            public_runs(self.db, self.now, False, focus="0"*64)

    def test_same_adjustments_announcement_and_sector_without_unrelated_projections(self):
        first = _batch("2020-01-02", None)
        target = _batch("2020-01-03", first["trade_date"])
        for run in (first, target, _batch("2020-01-06", target["trade_date"])):
            save(self.db, run, self.now)
        full = public_runs(self.db, self.now, False, minutes=True, sector_history=True)
        selected = full[1]
        a, b = selected["rows"]
        key = self.db, self.now, False, a["signal_id"], a["snapshot_id"]
        self.assertIsNone(chart_reader.read_chart(*key[:-1], b["snapshot_id"]))
        self.assertIsNone(chart_reader.read_chart(self.db, self.now, True, *key[-2:]))
        for period, basis in (("day", "unadjusted"), ("week", "forward"), ("5m", "backward")):
            expected = chart_series(full, selected, a["entity_id"], period, basis)
            with patch.object(chart_reader, "overview", wraps=chart_reader.overview) as summarize:
                actual = chart_reader.read_chart(*key, period=period, basis=basis)
                self.assertEqual(actual, expected)
                self.assertEqual(summarize.call_count, 1)
            self.assertEqual(actual["comparison"]["count"], 2)
            self.assertNotIn("private-", json.dumps(actual))
            if period == "day":
                self.assertIn("当时已知的风险", [m["title"] for m in actual["markers"]])
                self.assertEqual(len(actual["points"]), 2)
        sectors = chart_reader.read_chart(*key, sectors=True)
        self.assertEqual(sectors, rotation(selected, full))
        self.assertEqual(len(sectors["series"]), 2)
        self.assertNotIn("private-", json.dumps(sectors))
        self.assertNotIn("unit-bars-base", json.dumps(sectors))
        self.assertEqual(len(chart_reader.read_chart(self.db, self.now, False,
                         b["signal_id"], b["snapshot_id"])["points"]), 2)

    def test_daily_clock_and_later_risk_do_not_rewrite_the_frozen_marker(self):
        data, ref, scope = fixture("daily")
        instant = datetime.fromisoformat(ref["as_of"])
        now = instant + timedelta(minutes=1)
        run = analyze(data, ref, now, scope)
        save(self.db, run, now)
        row, = run["rows"]
        key = False, row["signal_id"], row["snapshot_id"]
        self.assertIsNone(chart_reader.read_chart(self.db, instant-timedelta(seconds=1), *key))
        ingest_events(self.db, *event_fixture(run), now)
        full = public_runs(self.db, now, False, minutes=True)
        self.assertEqual(full[0]["rows"][0]["status"], "blocked")
        actual = chart_reader.read_chart(self.db, now, *key)
        self.assertEqual(actual, chart_series(full, full[0], row["entity_id"], "day"))
        self.assertEqual(actual["markers"][0]["title"], "原判入选")
        self.assertNotIn("example.invalid", json.dumps(actual))

    def test_missing_prior_signal_is_not_a_shorter_price_series(self):
        first = _batch("2020-01-02", None)
        target = _batch("2020-01-03", first["trade_date"])
        for run in (first, target):
            save(self.db, run, self.now)
        with sqlite3.connect(self.db) as con:
            con.execute("DELETE FROM signals WHERE signal_id=?", (first["rows"][0]["signal_id"],))
        row = target["rows"][0]
        with self.assertRaises(ValueError):
            chart_reader.read_chart(self.db, self.now, False, row["signal_id"], row["snapshot_id"])

    def test_legacy_price_corruption_is_rejected_before_restore_or_display(self):
        run = _batch("2020-01-02", None)
        save(self.db, run, self.now)
        row = run["rows"][0]
        row["price"] = "1001"
        with sqlite3.connect(self.db) as con:
            con.execute("DROP TABLE close_reviews")  # earlier archive without the review digest
            con.execute("UPDATE runs SET frozen=?", (json.dumps(run),))
        destination = self.db.with_suffix(".backup")
        for check in (lambda: verify_archive(self.db), lambda: backup(self.db, destination),
                      lambda: public_runs(self.db, self.now, False, focus="latest"),
                      lambda: chart_reader.read_chart(self.db, self.now, False,
                                                      row["signal_id"], row["snapshot_id"])):
            with self.assertRaisesRegex(ValueError, "参考前收"):
                check()
        self.assertFalse(destination.exists())

    def test_changed_prior_evidence_cannot_be_used_by_either_view(self):
        first = _batch("2020-01-02", None)
        target = _batch("2020-01-03", first["trade_date"])
        for run in (first, target):
            save(self.db, run, self.now)
        row = target["rows"][0]
        with sqlite3.connect(self.db) as con:
            first["frozen_inputs"] = first["frozen_inputs"].replace("private-unrelated", "tampered")
            con.execute("UPDATE runs SET frozen=? WHERE trade_date=?", (json.dumps(first), first["trade_date"]))
        for sectors in (True, False):
            with self.assertRaises(ValueError):
                chart_reader.read_chart(self.db, self.now, False, row["signal_id"],
                                        row["snapshot_id"], sectors=sectors)
