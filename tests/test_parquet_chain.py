"""Offline integration with actual Parquet bytes. All prices and permits are fictional."""
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from tests.test_collection import endpoint, inputs
from tests.test_ths import A, B, fixture
from tests.test_ths_market import ms
from tianshu.archive import list_runs
from tianshu.collection import Reader
from tianshu.facts import _previous, _utc
from tianshu.operations import verify_archive
from tianshu.pool_archive import public_pools
from tianshu.scheduler import run
from tianshu.ths_dump_rows import reference
from tianshu.ths_dump_store import read_day, window
from tianshu.ths_dumps import local_file
from tianshu.ths_schedule import ENDPOINTS, HOST

try:
    HAS_ARROW = version("pyarrow") == "27.0.0"
except PackageNotFoundError:
    HAS_ARROW = False


def bar(day, price):
    return dict(thscode="990099.SZ", date_ms=ms(day), currency="CNY", interval="1d", adjusted="none",
                open_price=price, high_price=price, low_price=price, close_price=price,
                volume=100000.0, turnover=price * 100000.0)


@unittest.skipUnless(HAS_ARROW, "requires optional PyArrow 27.0.0")
class ParquetChain(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "unit.sqlite"
        key = self.root / "unit.key"
        key.touch(mode=0o600)
        key.write_text(secrets.token_hex(24))
        self.plan, self.data, self.now = inputs("https://example.invalid/")
        self.plan["sources"].append(HOST)
        self.plan["routes"]["daily"] = endpoint(ENDPOINTS["daily"], HOST, HOST) | dict(min_interval_ms=1)
        snapshot = self.data.pop("daily")["snapshot"]
        del snapshot["observations"], snapshot["evidence"][0]["amount"]
        self.now = self.now.replace(minute=35)
        self.data["daily_inputs"] = dict(snapshot=snapshot,
            trading_scope=dict(trade_date=self.now.date().isoformat(), batch_id=self.plan["batch_id"],
                               upstream=HOST, evidence_ref="isolated-scope", daily="full_day", snapshot="full_day"))
        self.plan["routes"]["daily_inputs"] = endpoint("https://example.invalid/daily_inputs",
                                                        snapshot["market"]["source"], "unit-local")
        grant = dict(kinds=["daily-k", "daily-k-10d", "adjustment-factors"], evidence_ref="test-directory",
                     max_file_bytes=200000, max_bytes=100000, max_rows=100, use_daily=True, download_host=None)
        self.plan["financial_api"] = dict(key_file=str(key), valid_seconds=15, auction=False, market_dumps=grant)
        self.day = self.now.date().isoformat()
        self.calls = []
        self.enterContext(patch("tianshu.collection._download", self.download))

    def download(self, url, query, timeout, size, *, api_key=None, before_send=None):
        if before_send:
            before_send()
        name = url.path.split("/")[-1]
        self.calls.append(name)
        if url.geturl() == ENDPOINTS["daily-k-10d"]:
            host = self.plan["financial_api"]["market_dumps"]["download_host"]
            until = (self.now+timedelta(minutes=3)).astimezone(timezone.utc)
            data = dict(presigned_url="https://"+host+"/file?unit=example", presigned_url_expires_at=until.isoformat())
            return 200, json.dumps(dict(code=0, request_id="sample", message="ok", data=data)).encode()
        if url.hostname == HOST:
            self.assertEqual(url.geturl(), ENDPOINTS["primary"])
            return 200, json.dumps(fixture("snapshot", [A], self.now)).encode()
        self.assertEqual(url.hostname, "example.invalid")
        self.assertIsNone(api_key)
        if name == "reference" and self.calls.count(name) == 1:
            raise TimeoutError()
        return json.dumps(self.data[name]).encode()

    def reader(self):
        return Reader(self.db, self.plan, lambda: self.now)

    def load(self, kind, rows):
        import pyarrow as pa
        import pyarrow.parquet as pq
        path = self.root / (kind + ".parquet")
        path.touch(mode=0o600)
        pq.write_table(pa.Table.from_pylist(rows), path, row_group_size=2)
        receipt = local_file(self.reader(), kind, path)
        self.assertEqual(receipt["digest"], sha256(path.read_bytes()).hexdigest())
        return receipt

    def test_revision_and_factors_survive_restart_but_do_not_replace_independent_prices(self):
        days = [self.day]
        while len(days) < 12:
            days.insert(0, _previous(days[0]))
        first = self.now
        base = self.load("daily-k", [bar(day, 128.0) for day in reversed(days[:-1])])
        self.assertEqual((base["days"], base["received"]), (11, _utc(first)))
        self.now += timedelta(seconds=1)
        delta = [bar(day, 128.0) for day in days[-10:-2]] + [bar(days[-2], 129.0), bar(self.day, 102.0)]
        change = self.load("daily-k-10d", delta)
        self.assertEqual((change["days"], change["revisions"]), (10, 1))
        event = dict(thscode="990099.SZ", ticker="990099", currency="CNY", ex_date_ms=ms(self.day),
                     dividend_per_share=0.3, per_share_bonus=0.1, allotment_ratio=0.2, allotment_price=6.5)
        missing = event | dict(thscode="990098.SH", ticker="990098", allotment_ratio=None)
        self.load("adjustment-factors", [event, missing])
        reader = self.reader()
        self.assertEqual(local_file(reader, "daily-k", self.root / "daily-k.parquet"), base)
        self.assertEqual(read_day(reader, days[-2], first)[A]["close_cny_unadjusted"], 128)
        self.assertEqual(read_day(reader, self.day, first), {})
        self.assertEqual(read_day(reader, self.day, first, actions=True), {})
        bars = window(reader, A, days, self.now)
        self.assertEqual([b["trade_date"] for b in bars], days)
        prior = bars[-2]["close_cny_unadjusted"]
        events = read_day(reader, self.day, self.now, actions=True)
        self.assertEqual((prior, reference(prior, events[A])), (129, 100))
        self.assertIsNone(reference(prior, events[B]))
        self.assertNotIn("reference_close_cny", bars[-1])
        self.assertFalse(self.calls)

        def cycle():
            return run(self.db, self.plan, once=True, clock=lambda: self.now)["close"]

        self.data["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.now.isoformat()
        self.assertEqual(cycle()["state"], "timeout")
        self.assertFalse(list_runs(self.db, self.now))
        self.now += timedelta(seconds=4)
        closed = cycle()
        self.assertEqual((closed["state"], closed["eligible"]), ("new", 1))
        self.assertEqual(cycle()["state"], "complete")
        self.assertEqual(self.calls, ["context", "snapshot", "daily_inputs", "reference", "reference"])
        self.assertEqual(verify_archive(self.db)["runs"], 1)
        decision, = list_runs(self.db, self.now)
        row, = decision["rows"]
        self.assertEqual((row["entity_id"], row["price"], row["prior"], row["pct"]), (A, "102", "100", "+2.00"))
        frozen = public_pools(self.db, self.now, False, row["signal_id"], row["snapshot_id"])
        detail, = frozen["rows"]
        # Imported source bars alone cannot create earlier frozen decisions.
        self.assertEqual((detail["signal_id"], detail["history_count"]), (row["signal_id"], 1))

    def test_late_row_group_conflict_does_not_publish_a_partial_revision(self):
        before = self.load("daily-k", [bar(self.day, 102.0)])
        self.now += timedelta(seconds=1)
        prior = _previous(self.day)
        with self.assertRaisesRegex(ValueError, "同批同股同日原件冲突"):
            self.load("daily-k", [bar(prior, 100.0), bar(self.day, 103.0), bar(self.day, 104.0)])
        reader = self.reader()
        self.assertEqual(read_day(reader, prior, self.now), {})
        self.assertEqual(read_day(reader, before["last"], self.now)[A]["close_cny_unadjusted"], 102)
        self.assertFalse(self.calls)

    def test_cli_previews_without_a_key_or_baseline_then_imports_locally(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        from tianshu import owner
        from tianshu.__main__ import main
        profile = self.root/"approved.json"
        profile.touch(mode=0o600)
        self.plan["financial_api"]["key_file"] = str(self.root/"absent")
        profile.write_text(json.dumps(self.plan))
        password = secrets.token_urlsafe(24)
        owner.initialize(self.db, password, self.now)
        file = self.root/"local.parquet"
        file.touch(mode=0o600)
        days = [self.day]
        for _ in range(9):
            days.insert(0, _previous(days[0]))
        pq.write_table(pa.Table.from_pylist([bar(day, 102.0) for day in days]), file)
        def cli(*options):
            args = ["tianshu", "schedule", str(profile), "--db", str(self.db), *options, str(file)]
            with (patch("sys.argv", args), patch("tianshu.scheduler.datetime", wraps=datetime) as clock,
                  patch("tianshu.owner_cli.read_secret", return_value=password), patch("tianshu.scheduler.print") as emit):
                clock.now.return_value = self.now
                main()
                return json.loads(emit.call_args.args[0])
        report = cli("--preview-10d")
        self.assertEqual((report["published"], report["days"], report["by_day"]), (False, 10, dict.fromkeys(days, 1)))
        self.assertEqual(read_day(self.reader(), self.day, self.now), {})
        # Independently supplied baseline, never promote the preview file.
        file = self.root/"base.parquet"
        file.touch(mode=0o600)
        pq.write_table(pa.Table.from_pylist([bar(day, 102.0) for day in [_previous(days[0]), *days]]), file)
        self.assertEqual(cli("--import-dump", "daily-k")["rows"], 11)
        self.assertEqual(read_day(self.reader(), self.day, self.now)[A]["close_cny_unadjusted"], 102)
        self.assertFalse(self.calls)

    def test_authorized_increment_reuses_the_same_budget_on_scheduler_restart(self):
        import pyarrow as pa
        import pyarrow.parquet as pq
        grant = self.plan["financial_api"]["market_dumps"]
        grant.update(auto_increment=True, download_host="example.invalid")
        def cycle():
            return run(self.db, self.plan, once=True, clock=lambda: self.now)["close"]["state"]
        self.assertEqual(cycle(), "rejected")
        self.assertEqual(self.calls, ["context"])  # No baseline. Never auto-sign full or delta.
        days = [self.day]
        for _ in range(9):
            days.insert(0, _previous(days[0]))
        base = [bar(day, 100.0) for day in days[:-1]]
        self.load("daily-k", base)
        self.now += timedelta(seconds=4)
        def transfer(reader, policy, ticket, stream):
            pq.write_table(pa.Table.from_pylist(base + [bar(self.day, 102.0)]), stream)
        with patch("tianshu.ths_dumps._copy", side_effect=transfer) as receive:
            self.assertEqual(cycle(), "waiting")
            self.now += timedelta(seconds=1)
            self.data["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.now.isoformat()
            self.assertEqual(cycle(), "timeout")
            self.now += timedelta(seconds=4)
            self.assertEqual(cycle(), "new")
            self.assertEqual(cycle(), "complete")
            receive.assert_called_once()
        self.assertEqual(self.reader().state["budgets"][HOST]["count"], 2)
        self.assertEqual(self.calls, ["context", "download-url", "snapshot", "daily_inputs", "reference", "reference"])
