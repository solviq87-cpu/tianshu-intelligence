"""Private temporary runtime. Inputs are synthetic decoded Parquet row groups."""

from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_collection import inputs
from tests.test_ths_dump_rows import DAILY, EVENT
from tests.test_ths_market import AT, DAY, ms
from tianshu.collection import Reader
from tianshu.facts import _previous
from tianshu.ths_dump_store import ingest, read_day, window


class Receipts(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory()))/"unit.sqlite"
        self.plan, _, _ = inputs("https://example.invalid/")
        self.plan.update(valid_from=(AT-timedelta(days=1)).isoformat(), valid_until=(AT+timedelta(days=1)).isoformat())
        self.now = AT
        self.reader = Reader(self.db, self.plan, lambda: self.now)
        self.days = [DAY]
        while len(self.days) < 12:
            self.days.insert(0, _previous(self.days[0]))
        self.bars = [DAILY | dict(date_ms=ms(d)) for d in self.days]
        self.key = "SH:stock:600001"

    def add(self, batches, *, tag="source", kind="daily-k", max_rows=100, max_bytes=100000):
        return ingest(self.reader, kind, batches, self.now, digest=sha256(tag.encode()).hexdigest(),
                      max_rows=max_rows, max_bytes=max_bytes)

    def test_sort_deduplicate_first_receipt_overlap_revisions_and_window(self):
        first = self.bars[:5]
        columns = {k:[r[k] for r in reversed(first)] for k in DAILY}
        summary = self.add([columns, [first[0] | dict(open_price=Decimal("10.110"))]])
        self.assertEqual((summary["rows"], summary["days"], summary["first"]), (5, 5, self.days[0]))
        self.assertEqual(read_day(self.reader, self.days[0], AT-timedelta(seconds=1)), {})
        self.assertEqual(window(self.reader, self.key, self.days, AT), [])
        self.now += timedelta(minutes=1)
        latest = self.bars[-10:]
        latest[0] = latest[0] | dict(close_price=10.60)
        correction = self.add([latest], kind="daily-k-10d", tag="delta")
        self.assertEqual(correction["revisions"], 1)
        self.assertEqual(read_day(self.reader, self.days[2], AT)[self.key]["close_cny_unadjusted"], Decimal("10.5"))
        replay = self.add([first], tag="source")
        self.assertEqual(replay, summary)
        result = window(self.reader, self.key, self.days, self.now.isoformat())
        self.assertEqual(len(result), 12)
        self.assertEqual(result[2]["close_cny_unadjusted"], Decimal("10.6"))
        self.assertEqual(window(self.reader, self.key, self.days[::2], self.now), [])
        self.assertEqual(window(self.reader, "SH:stock:600002", self.days, self.now), [])
        with self.assertRaises(ValueError):
            self.add([latest], tag="source")
        self.assertFalse(list(self.db.parent.rglob("sort")))

    def test_atomic_refusal_of_ambiguous_or_incomplete_import(self):
        self.add([self.bars[:4]])
        self.now += timedelta(seconds=1)
        for batches, options in (
            ([self.bars[-10:]], dict(kind="daily-k-10d")),
            ([self.bars], dict(kind="daily-k-10d")),
            ([self.bars], dict(max_bytes=5)), ([self.bars], dict(max_rows=5)),
            ([self.bars, [DAILY | dict(close_price=10.60)]], {}),
            ([dict(thscode=["600001.SH"], date_ms=[])], {}),
            ([[]], {}),
        ):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.add(batches, tag="bad", **options)
        self.assertEqual(read_day(self.reader, DAY, self.now), {})
        self.assertEqual(len(list(self.db.parent.rglob("*.rows"))), 4)
        self.assertEqual(len(window(self.reader, self.key, self.days[:4], self.now)), 4)

    def test_partial_revision_cannot_erase_a_previously_received_security(self):
        bars = self.bars[-10:]
        self.add([bars, [bars[0] | dict(thscode="600002.SH")]])
        self.now += timedelta(seconds=2)
        with self.assertRaises(ValueError):
            self.add([bars], tag="cut", kind="daily-k-10d")
        self.assertEqual(len(read_day(self.reader, self.days[-10], self.now)), 2)

    def test_same_day_factor_is_independent_and_only_visible_with_current_authority(self):
        self.add([[DAILY]])
        self.add([[EVENT]], kind="adjustment-factors", tag="event")
        fx = read_day(self.reader, DAY, AT, actions=True)
        self.assertEqual(fx[self.key]["allotment_ratio"], Decimal("0.2"))
        self.assertNotIn("allotment_ratio", read_day(self.reader, DAY, AT)[self.key])
        another = Reader(self.db, self.plan | dict(evidence_ref="different-permit"), lambda: self.now)
        self.assertEqual(read_day(another, DAY, AT), {})
        self.plan["local_analysis_and_archive"] = False
        with self.assertRaises(ValueError):
            read_day(self.reader, DAY, AT)
        self.plan["local_analysis_and_archive"] = True
        self.now += timedelta(days=1)
        with self.assertRaises(ValueError):
            read_day(self.reader, DAY, AT)

    def test_interrupted_commit_and_corrupted_immutable_receipts(self):
        self.add([[DAILY]])
        before = read_day(self.reader, DAY, AT)
        self.now += timedelta(minutes=1)
        from tianshu.collection_state import _replace

        def fail_manifest(path, raw):
            if path.name == "manifest":
                raise OSError("simulated commit interruption")
            _replace(path, raw)

        with patch("tianshu.ths_dump_store._replace", fail_manifest), self.assertRaises(OSError):
            self.add([[DAILY | dict(close_price=10.6)]], tag="revision")
        self.assertEqual(read_day(self.reader, DAY, self.now), before)
        part, = self.db.parent.rglob("*.rows")
        part.write_bytes(b"[]")
        with self.assertRaises(ValueError):
            read_day(self.reader, DAY, self.now)
        with self.assertRaises(ValueError):
            self.add([[DAILY]])
        manifest, = self.db.parent.rglob("manifest")
        manifest.write_bytes(manifest.read_bytes().replace(b"daily-k", b"unknown"))
        with self.assertRaises(ValueError):
            read_day(self.reader, DAY, self.now)
