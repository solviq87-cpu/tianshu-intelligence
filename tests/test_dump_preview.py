"""Offline preflight on synthetic decoded rows, without a market baseline."""

from datetime import timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_collection import endpoint, inputs
from tests.test_ths_dump_rows import DAILY
from tests.test_ths_market import AT, DAY, ms
from tianshu.collection import Reader
from tianshu.facts import _previous
from tianshu.ths_dump_store import ingest, read_day
from tianshu.ths_schedule import ENDPOINTS, HOST


class DumpPreview(TestCase):
    def setUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline")))
        folder = Path(self.enterContext(TemporaryDirectory()))
        plan, _, _ = inputs("https://example.invalid/")
        plan.update(valid_from=(AT-timedelta(days=1)).isoformat(), valid_until=(AT+timedelta(days=1)).isoformat())
        plan["sources"].append(HOST)
        plan["routes"]["daily_inputs"] = plan["routes"]["daily"]
        plan["routes"]["daily"] = endpoint(ENDPOINTS["daily"], HOST, HOST) | dict(min_interval_ms=1)
        self.grant = dict(kinds=["daily-k", "daily-k-10d"], evidence_ref="unit-dumps", download_host=None,
                          max_file_bytes=100000, max_bytes=100000, max_rows=100, use_daily=False)
        plan["financial_api"] = dict(key_file=str(folder/"unused"), valid_seconds=15, auction=False,
                                     market_dumps=self.grant)
        self.reader = Reader(folder/"unit.sqlite", plan, lambda: AT)
        self.days = [DAY]
        while len(self.days) < 10:
            self.days.insert(0, _previous(self.days[0]))
        self.bars = [DAILY | dict(date_ms=ms(d)) for d in self.days]
        self.options = dict(kind="daily-k-10d", received=AT, digest=sha256(b"sample").hexdigest(),
                            max_rows=100, max_bytes=100000, preview=True)

    def preview(self, batches, **changes):
        return ingest(self.reader, batches=batches, **(self.options | changes))

    def test_unique_coverage_does_not_supply_a_baseline_or_replace_existing_rows(self):
        columns = {k: [r[k] for r in reversed(self.bars)] for k in DAILY}
        batches = [columns, [DAILY | dict(close_price=Decimal("10.500")), DAILY | dict(thscode="000001.SZ")]]
        result = self.preview(batches)
        self.assertEqual((result["preview"], result["published"], result["digest"]),
                         (True, False, self.options["digest"]))
        self.assertEqual((result["days"], result["first"], result["last"]), (10, self.days[0], DAY))
        self.assertEqual((result["securities"], result["rows"]), (2, 11))
        self.assertEqual(result["by_day"], {d: 2 if d == DAY else 1 for d in self.days})
        self.assertFalse(list(self.reader.path.parent.iterdir()))
        self.assertEqual(read_day(self.reader, DAY, AT), {})
        with self.assertRaisesRegex(ValueError, "三日重叠"):
            self.preview(batches, preview=False)
        full = self.preview(batches, kind="daily-k", preview=False)
        self.assertEqual(result["bytes"], full["bytes"])
        before = read_day(self.reader, DAY, AT)
        self.preview([self.bars[:-1], [DAILY | dict(close_price=10.6)]], digest=sha256(b"revision").hexdigest())
        self.assertEqual(read_day(self.reader, DAY, AT), before)

    def test_invalid_scope_time_calendar_conflict_and_limits_leave_no_files(self):
        extra = DAILY | dict(date_ms=ms(_previous(self.days[0])))
        for rows, options in (
            ([], {}), (self.bars[:4]+self.bars[5:], {}), ([extra]+self.bars, {}),
            (self.bars+[DAILY | dict(close_price=10.6)], {}),
            (self.bars, dict(received=AT.replace(hour=14))), (self.bars, dict(received=AT+timedelta(seconds=1))),
            (self.bars, dict(kind="daily-k")), (self.bars, dict(kind="adjustment-factors")),
            (self.bars, dict(preview=1)), (self.bars, dict(digest="bad")),
            (self.bars+[DAILY], dict(max_rows=10)), (self.bars, dict(max_rows=101)),
            (self.bars, dict(max_bytes=4)), (self.bars, dict(max_bytes=100001)),
        ):
            with self.subTest(options=options, count=len(rows)), self.assertRaises(ValueError):
                self.preview([rows], **options)
            self.assertFalse(list(self.reader.path.parent.iterdir()))
        with patch("tianshu.ths_dump_store.capacity", return_value={"enough": False}), self.assertRaises(ValueError):
            self.preview([self.bars])
        self.grant["kinds"].remove("daily-k-10d")
        with self.assertRaises(ValueError):
            self.preview([self.bars])

    def test_decoder_tail_and_permission_are_checked_before_return(self):
        def stream(revoke):
            yield self.bars
            if revoke:
                self.reader.plan["local_analysis_and_archive"] = False
            else:
                raise ValueError("文件摘要已改变")

        for revoke in (False, True):
            with self.assertRaises(ValueError):
                self.preview(stream(revoke))
            self.assertFalse(list(self.reader.path.parent.iterdir()))
