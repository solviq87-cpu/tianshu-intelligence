"""Exercise the ordinary scheduler. Only synthetic receipts, fail on all socket I/O."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from tests.test_auto_session import live_profile
from tests.test_collection import inputs, endpoint
from tests.test_refresh import Clock, seed
from tests.test_ths import fixture, A, B
from tianshu import ths
from tianshu.archive import list_runs
from tianshu.collection import Reader, _download
from tianshu.operations import verify_archive
from tianshu.review import public_reviews
from tianshu.scheduler import run
from tianshu.ths_schedule import HOST, ENDPOINTS


class NativeSchedule(TestCase):
    def setUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = self.root / "work.sqlite"
        self.key = self.root / "private.key"
        self.key.touch(mode=0o600)
        self.placeholder = secrets.token_hex(24)
        self.key.write_text(self.placeholder)
        self.plan, self.bodies, self.at = inputs("https://example.invalid/")
        self.at = self.at.replace(minute=35)
        self.bodies["daily_inputs"] = dict(snapshot=self.bodies.pop("daily")["snapshot"],
            trading_scope=dict(trade_date=self.at.date().isoformat(), batch_id=self.plan["batch_id"],
                               upstream=HOST, evidence_ref="isolated-scope", daily="full_day", snapshot="full_day"))
        evidence = self.bodies["daily_inputs"]["snapshot"]
        del evidence["observations"]
        del evidence["evidence"][0]["amount"]
        self.plan["routes"]["daily_inputs"] = endpoint("https://example.invalid/daily_inputs",
                                                       evidence["market"]["source"], "unit-local")
        self.enable("daily")
        self.calls = []
        self.failures = {}
        self.enterContext(patch("tianshu.collection._download", self.download))

    def enable(self, kind):
        self.plan["sources"].append(HOST)
        self.plan["routes"][kind] = endpoint(ENDPOINTS[kind], HOST, HOST) | dict(min_interval_ms=500)
        self.plan["financial_api"] = dict(key_file=str(self.key), valid_seconds=12, auction=kind == "primary")

    def download(self, url, query, timeout, limit, *, api_key=None, before_send=None):
        if before_send:
            before_send()
        key = url.path.split("/")[-1]
        self.calls.append(key)
        if url.hostname == "example.invalid":
            self.assertIsNone(api_key)
            if key in self.failures:
                raise self.failures[key]
            return json.dumps(self.bodies[key]).encode()
        self.assertEqual(api_key, self.placeholder)
        self.assertNotIn(self.placeholder, str(query))
        self.assertIn(url.geturl(), ENDPOINTS.values())
        if url.path.endswith("/historical-batch"):
            self.assertEqual((query["interval"], query["adjust"]), ("1d", "none"))
            kind = "daily"
        else:
            kind = "auction" if "stage" in query else "snapshot"
        if kind in self.failures:
            status, data = self.failures[kind]
        else:
            entities = [v[-2:]+":stock:"+v[:6] for v in query["thscodes"].split(",")]
            status = 200
            data = fixture(kind, entities, self.at, stage=query.get("stage"), batch=kind=="daily")
        return status, json.dumps(data).encode()

    def cycle(self):
        return run(self.db, self.plan, clock=lambda: self.at, once=True)["close"]["state"]

    def test_replacing_key_during_approval_requires_a_new_start(self):
        from tianshu.scheduler import execute
        profile = self.root / "plan.json"
        profile.touch(mode=0o600)
        profile.write_text(json.dumps(self.plan))
        args = SimpleNamespace(db=self.db, profile=profile, stop=False, once=True,
                               background=False, required_bytes=None)
        with (patch("tianshu.scheduler.owner.recovery_revision", return_value=1),
              patch("tianshu.scheduler.owner_cli.verify",
                    side_effect=lambda db: self.key.write_text(secrets.token_hex(24))),
              patch("tianshu.scheduler.datetime", wraps=type(self.at)) as clock):
            clock.now.return_value = self.at
            with self.assertRaises(ValueError):
                execute(args)
        self.assertFalse(self.calls)

    def test_daily_caches_each_leg_across_quota_wait_and_missing_independent_price(self):
        self.assertEqual(self.cycle(), "waiting")
        self.assertEqual(self.cycle(), "waiting")
        self.assertEqual(self.calls, ["context", "historical-batch"])
        self.at += timedelta(milliseconds=500)
        self.bodies["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.at.isoformat()
        self.failures["reference"] = TimeoutError()
        self.assertEqual(self.cycle(), "timeout")
        self.assertFalse(self.db.exists())
        del self.failures["reference"]
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle(), "new")
        self.assertEqual(self.cycle(), "complete")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "daily_inputs",
                                      "reference", "reference"])
        self.assertEqual(verify_archive(self.db)["runs"], 1)
        result, = list_runs(self.db, self.at)
        row, = result["rows"]
        self.assertEqual((result["source"], result["benchmark_source"]), (HOST, "unit-price"))
        self.assertEqual((row["price"], row["prior"], row["amount"], row["bar"]["volume"]),
                         ("102", "100", "10200000", "100000"))
        review, = public_reviews(self.db, self.at, False)
        self.assertEqual(review["rows"][0]["signal_id"], row["signal_id"])
        for p in self.root.rglob("*"):
            if p.is_file() and p != self.key:
                self.assertNotIn(self.placeholder.encode(), p.read_bytes())

    def test_raw_identity_from_the_same_roster_preserves_unknown_risk_and_independent_hits(self):
        from tianshu.pool_archive import public_pools
        self._add_stock(B, "ST合成乙", st=True)
        data = self.bodies["daily_inputs"]
        snapshot = data["snapshot"]
        for key in ("risk", "scores", "next_session"):
            del snapshot["market"][key]
        for row in snapshot["evidence"]:
            for field in ("name", "sector", "is_st", "tradable", "announcements", "sector_risk",
                          "factors", "turnover_pct"):
                del row[field]
        snapshot["evidence"].reverse()
        for _ in range(2):
            self.assertEqual(self.cycle(), "waiting")
            self.at += timedelta(milliseconds=500)
        for row in snapshot["evidence"]:
            row["known_at"] = self.at.isoformat()
        self.failures["reference"] = TimeoutError()
        self.assertEqual(self.cycle(), "timeout")
        reader = Reader(self.db, self.plan, lambda: self.at)
        raw = reader.path.with_name(reader.path.name + "." + reader.day + ".daily_inputs")
        self.assertEqual(json.loads(raw.read_bytes()), data)
        del self.failures["reference"]
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle(), "new")
        self.assertEqual(self.cycle(), "complete")
        self.assertEqual(self.calls.count("context"), 1)
        self.assertEqual(self.calls.count("daily_inputs"), 1)
        decision, = list_runs(self.db, self.at)
        rows = {row["entity_id"]: row for row in decision["rows"]}
        self.assertEqual((rows[A]["status"], rows[B]["status"]), ("observe", "blocked"))
        self.assertTrue(all(r[1] == "unknown" for r in rows[A]["risk"]))
        self.assertTrue(any("动量独立命中" in r for r in rows[A]["reasons"]))
        pools = public_pools(self.db, self.at, False, rows[A]["signal_id"], rows[A]["snapshot_id"])
        self.assertEqual(len(pools["pools"]), 22)
        self.assertEqual(len(public_reviews(self.db, self.at, False)), 1)
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_incomplete_supplement_is_not_pinned_or_repaired_with_a_local_clock(self):
        self.assertEqual(self.cycle(), "waiting")
        self.at += timedelta(milliseconds=500)
        snapshot = self.bodies["daily_inputs"]["snapshot"]
        row, = snapshot["evidence"]
        self.assertEqual(self.cycle(), "rejected")  # earlier than the actual snapshot
        row["known_at"] = self.at.isoformat()
        for record, key in ((snapshot["market"], "trade_date"), (row, "known_at")):
            self.at += timedelta(seconds=10)
            with patch.dict(record):
                del record[key]
                self.assertEqual(self.cycle(), "rejected")
        self.assertNotIn("daily_inputs", Reader(self.db, self.plan, lambda: self.at).state["receipts"])
        self.assertNotIn("reference", self.calls)
        self.at += timedelta(seconds=15)
        self.assertEqual(self.cycle(), "new")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot"] + ["daily_inputs"] * 4
                         + ["reference"])

    def test_prior_price_window_stays_distinct_from_final_day_totals(self):
        self.at = self.at.replace(minute=8)
        self.assertEqual(self.cycle(), "waiting")
        self.assertEqual(self.calls, ["context"])
        self.at = self.at.replace(minute=35)
        self.failures["daily"] = 200, fixture("daily", [A], self.at, volume=110000, amount=11220000, batch=True)
        self.failures["snapshot"] = 200, fixture("snapshot", [A], self.at.replace(minute=0))
        self.assertEqual(self.cycle(), "waiting")
        self.at += timedelta(seconds=1)
        inputs = self.bodies["daily_inputs"]
        ev = inputs["snapshot"]["evidence"][0]
        ev.update(known_at=self.at.isoformat(),
                  amount_parts=dict(auction_cny=10200000, after_hours_cny=1020000, total_wan_cny=1122))
        scope = inputs.pop("trading_scope")
        self.assertEqual(self.cycle(), "rejected")
        self.assertFalse(self.db.exists())
        inputs["trading_scope"] = dict(scope, snapshot="auction", after_hours_shares={A: 10000})
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle(), "new")
        decision, = list_runs(self.db, self.at)
        row, = decision["rows"]
        self.assertEqual((row["price"], row["bar"]["volume"]), ("102", "110000"))
        self.assertEqual(Decimal(row["amount"]), 11220000)
        self.assertEqual(datetime.fromisoformat(row["source_time"]).minute, 0)
        _, frozen = json.loads(decision["frozen_inputs"])
        self.assertEqual(datetime.fromisoformat(frozen["evidence"][0]["bar"]["source_time"]).minute, 35)

    def test_benchmark_cannot_claim_the_native_daily_receipt_as_its_own(self):
        from hashlib import sha256
        receipt = json.dumps(fixture("daily", [A], self.at, batch=True)).encode()
        self.bodies["reference"]["benchmark"]["evidence_ref"] = sha256(receipt).hexdigest()
        self.assertEqual(self.cycle(), "waiting")
        self.at += timedelta(milliseconds=500)
        self.bodies["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.at.isoformat()
        self.assertEqual(self.cycle(), "conflict")
        self.assertEqual(self.cycle(), "conflict")
        self.assertFalse(self.db.exists())
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "daily_inputs", "reference"])

    def test_date_only_bar_needs_a_timed_final_snapshot_before_pinning(self):
        self.failures["daily"] = 200, fixture("daily", [A], self.at.replace(hour=0, minute=0), batch=True)
        self.assertEqual(self.cycle(), "waiting")
        self.at += timedelta(milliseconds=500)
        self.failures["snapshot"] = 200, fixture("snapshot", [A], self.at.replace(minute=0))
        self.assertEqual(self.cycle(), "rejected")
        self.assertNotIn("daily_inputs", self.calls)
        self.at += timedelta(seconds=self.plan["retry_seconds"])
        final = self.at.replace(minute=30, second=0, microsecond=0)
        self.failures["snapshot"] = 200, fixture("snapshot", [A], final)
        self.bodies["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.at.isoformat()
        self.assertEqual(self.cycle(), "new")
        self.assertEqual(self.cycle(), "complete")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "snapshot",
                                      "daily_inputs", "reference"])
        decision, = list_runs(self.db, self.at)
        _, frozen = json.loads(decision["frozen_inputs"])
        self.assertEqual(datetime.fromisoformat(frozen["evidence"][0]["bar"]["source_time"]), final)

    def test_explicit_intraday_clock_is_not_a_date_only_bar(self):
        packet = fixture("daily", [A], self.at.replace(hour=14), batch=True)
        self.failures["daily"] = 200, packet
        self.assertEqual(self.cycle(), "rejected")
        self.assertEqual(self.calls, ["context", "historical-batch"])
        self.at += timedelta(seconds=self.plan["retry_seconds"])
        packet["data"]["item"][0]["timestamp"] = None
        self.assertEqual(self.cycle(), "waiting")
        self.at += timedelta(milliseconds=500)
        self.bodies["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.at.isoformat()
        self.assertEqual(self.cycle(), "new")
        decision, = list_runs(self.db, self.at)
        _, frozen = json.loads(decision["frozen_inputs"])
        self.assertEqual(datetime.fromisoformat(frozen["evidence"][0]["bar"]["source_time"]), self.at)

    def test_total_amount_or_time_does_not_override_a_contrary_full_day_print(self):
        self.failures["daily"] = 200, fixture("daily", [A], self.at, volume=110000, amount=11220000, batch=True)
        self.assertEqual(self.cycle(), "waiting")
        self.at += timedelta(seconds=1)
        self.bodies["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.at.isoformat()
        self.assertEqual(self.cycle(), "rejected")
        self.assertNotIn("reference", self.calls)
        self.assertFalse(self.db.exists())

    def _add_stock(self, key, name, *, st=False):
        stocks = self.bodies["context"]["master"]["securities"]
        stocks[key] = dict(stocks[A], name=name, is_st=st)
        rows = self.bodies["daily_inputs"]["snapshot"]["evidence"]
        rows.append(dict(rows[0], entity_id=key, name=name, is_st=st))
        self.bodies["reference"]["closes"][key] = 102
        self.bodies["reference"]["reference_closes"][key] = 100

    def test_waiting_does_not_reparse_every_snapshot_but_final_assembly_replays_each(self):
        for i in range(99):
            self._add_stock(f"SH:stock:{991000+i}", f"合成乙{i}")
        self.plan["routes"]["daily"]["daily_limit"] = 110
        with patch("tianshu.ths.parse", wraps=ths.parse) as parse:
            for _ in range(109):
                self.assertEqual(self.cycle(), "waiting")
                self.at += timedelta(milliseconds=500)
            self.assertLessEqual(parse.call_count, 120)
            self.assertNotIn("daily_inputs", self.calls)
            for row in self.bodies["daily_inputs"]["snapshot"]["evidence"]:
                row["known_at"] = self.at.isoformat()
            self.assertEqual(self.cycle(), "new")
            ticks = [(c.args[1], c.args[5]) for c in parse.call_args_list if c.args[0] == "snapshot"]
            self.assertEqual(len(ticks), 200)
            self.assertEqual(ticks[:100], ticks[100:])
            self.assertEqual(self.calls.count("historical-batch"), 10)
            self.assertEqual(self.calls.count("snapshot"), 100)
            self.assertEqual(self.calls.count("reference"), 1)
        review, = public_reviews(self.db, self.at, False)
        self.assertEqual(review["coverage"]["total"], 100)

    def test_replay_catches_changed_snapshot_after_quota_wait_before_reference(self):
        self._add_stock(B, "合成乙")
        self.assertEqual(self.cycle(), "waiting")
        reader = Reader(self.db, self.plan, lambda: self.at)
        previous = set(reader.state["receipts"])
        self.at += timedelta(milliseconds=500)
        self.assertEqual(self.cycle(), "waiting")
        reader = Reader(self.db, self.plan, lambda: self.at)
        key, = reader.state["receipts"].keys() - previous
        path = reader.path.with_name(reader.path.name + "." + reader.day + "." + key)
        path.write_bytes(path.read_bytes() + b" ")
        self.at += timedelta(milliseconds=500)
        self.assertEqual(self.cycle(), "rejected")
        self.assertNotIn("daily_inputs", self.calls)
        self.assertNotIn("reference", self.calls)
        self.assertFalse(self.db.exists())

    def _partial_daily(self, *, empty=False, late=False):
        self._add_stock(B, "ST合成乙", st=True)
        first = fixture("daily", [A], self.at, batch=True)
        if empty:
            first["data"]["item"].append(dict(thscode="990098.SH", timestamp=None, item=[]))
        if late:
            early = fixture("daily", [B], self.at.replace(minute=29, second=59), batch=True)
            first["data"]["item"].extend(early["data"]["item"])
        self.failures["daily"] = 200, first
        requests = []

        def download(url, query, *args, **kwargs):
            if url.geturl() == ENDPOINTS["daily"]:
                requests.append(query["thscodes"])
            return self.download(url, query, *args, **kwargs)

        self.enterContext(patch("tianshu.collection._download", download))
        self.assertEqual(self.cycle(), "waiting")
        return requests, first

    def test_unfinished_day_and_missing_prices_retry_only_the_outstanding_stock(self):
        requests, _ = self._partial_daily(late=True)
        self.at += timedelta(milliseconds=500)
        packet = fixture("daily", [B], self.at.replace(minute=30, microsecond=0), batch=True)
        packet["data"]["item"][0]["item"][0]["close_price"] = None
        self.failures["daily"] = 200, packet
        self.assertEqual(self.cycle(), "rejected")
        self.assertEqual(requests, ["990098.SH,990099.SZ", "990098.SH"])
        self.assertNotIn("snapshot", self.calls)
        self.at += timedelta(seconds=self.plan["retry_seconds"])
        packet["data"]["item"][0]["item"][0]["close_price"] = 102
        self.assertEqual(self.cycle(), "waiting")
        self.assertEqual(requests[-1], "990098.SH")
        self.at += timedelta(milliseconds=500)
        tick = fixture("snapshot", [B], self.at)
        tick["data"]["item"][0]["high_price"] = None
        self.failures["snapshot"] = 200, tick
        self.assertEqual(self.cycle(), "rejected")
        self.assertNotIn("daily_inputs", self.calls)
        self.assertFalse(self.db.exists())
        self.failures.clear()
        self.at += timedelta(seconds=self.plan["retry_seconds"])
        self.assertEqual(self.cycle(), "waiting")
        self.at += timedelta(milliseconds=500)
        for row in self.bodies["daily_inputs"]["snapshot"]["evidence"]:
            row["known_at"] = self.at.isoformat()
        self.assertEqual(self.cycle(), "new")
        self.assertEqual(self.cycle(), "complete")
        self.assertEqual(self.calls, ["context"] + ["historical-batch"] * 3 + ["snapshot"] * 3
                         + ["daily_inputs", "reference"])
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_partial_daily_restarts_with_only_gaps_and_empty_retry_waits(self):
        requests, first = self._partial_daily(empty=True)
        reader = Reader(self.db, self.plan, lambda: self.at)
        key, = (k for k in reader.state["receipts"] if k.startswith("ths-"))
        receipt = reader.state["receipts"][key]
        self.assertEqual(datetime.fromisoformat(receipt["at"]), self.at)
        path = reader.path.with_name(reader.path.name + "." + reader.day + "." + key)
        self.assertEqual(path.read_bytes(), json.dumps(first).encode())

        self.at += timedelta(milliseconds=500)
        self.failures["daily"] = 200, fixture("daily", [], self.at, batch=True)
        self.assertEqual(self.cycle(), "rejected")
        del self.failures["daily"]
        self.at += timedelta(seconds=2)
        self.assertEqual(self.cycle(), "rejected")
        self.assertEqual(requests, ["990098.SH,990099.SZ", "990098.SH"])
        self.assertFalse(self.db.exists())
        self.at += timedelta(seconds=1)
        for state in ("waiting", "waiting", "new"):
            for row in self.bodies["daily_inputs"]["snapshot"]["evidence"]:
                row["known_at"] = self.at.isoformat()
            self.assertEqual(self.cycle(), state)
            self.at += timedelta(milliseconds=500)
        self.assertEqual(self.cycle(), "complete")
        self.assertEqual(requests, ["990098.SH,990099.SZ", "990098.SH", "990098.SH"])
        state = Reader(self.db, self.plan, lambda: self.at).state
        self.assertEqual(state["receipts"][key], receipt)
        self.assertEqual(state["budgets"][HOST]["count"], 5)
        self.assertEqual(self.calls.count("reference"), 1)
        decision, = list_runs(self.db, self.at)
        self.assertEqual({r["entity_id"]: r["status"] for r in decision["rows"]},
                         {A: "eligible", B: "blocked"})
        review, = public_reviews(self.db, self.at, False)
        self.assertEqual(review["coverage"]["total"], 2)
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_gap_reply_cannot_overwrite_an_already_accepted_security(self):
        requests, _ = self._partial_daily()
        self.at += timedelta(milliseconds=500)
        self.failures["daily"] = 200, fixture("daily", [B, A], self.at, price=103,
                                              amount=10300000, batch=True)
        self.assertEqual(self.cycle(), "rejected")
        self.assertEqual(requests, ["990098.SH,990099.SZ", "990098.SH"])
        self.assertNotIn("reference", self.calls)
        self.assertFalse(self.db.exists())

    def _calendar(self, *, agrees=True, limit=False):
        day = self.at.date()
        self.plan["financial_api"]["supplements"] = [
            dict(kind="trading-days", params={}, evidence_ref="isolated-scope")]
        def download(url, query, timeout, size, *, api_key=None, before_send=None):
            if before_send:
                before_send()
            if url.geturl() != ENDPOINTS["trading-days"]:
                return self.download(url, query, timeout, size, api_key=api_key)
            self.assertEqual((api_key, query), (self.placeholder, {}))
            self.calls.append("calendar")
            if limit:
                return 429, b'{"code":4001,"message":"daily_limited"}'
            at = datetime.fromisoformat(day.isoformat()+"T00:00:00+08:00")
            dates = [dict(date=day.strftime("%Y%m%d"), date_ms=int(at.timestamp())*1000)] if agrees else []
            data = dict(item=dates, timestamp=int(self.at.timestamp())*1000, extra="omit-this-field")
            return 200, json.dumps(dict(code=0, request_id="isolated", message="ok", data=data)).encode()
        self.enterContext(patch("tianshu.collection._download", download))
        self.assertEqual(self.cycle(), "waiting")
        for _ in range(2):
            self.at += timedelta(milliseconds=500)
            self.bodies["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.at.isoformat()
            state = self.cycle()
        return state

    def test_optional_calendar_shares_budget_and_receipt_across_restarts(self):
        self.assertEqual(self._calendar(), "new")
        self.assertEqual(self.cycle(), "complete")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot",
                                     "calendar", "daily_inputs", "reference"])
        state = Reader(self.db, self.plan, lambda: self.at).state
        self.assertEqual(state["budgets"][HOST]["count"], 3)
        receipt, = (self.root/"runtime").glob("*.proof-*")
        self.assertNotIn(b"omit-this-field", receipt.read_bytes())
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_disagreeing_calendar_keeps_the_day_open_for_investigation(self):
        self.assertEqual(self._calendar(agrees=False), "rejected")
        self.assertFalse(self.db.exists())
        self.assertNotIn("reference", self.calls)

    def _news_supplements(self, requested):
        self.plan["financial_api"]["supplements"] = [
            dict(kind=k, params=q, evidence_ref="unit-scope") for k, q, _ in requested]
        replies = {ENDPOINTS[k]: (k, data) for k, _, data in requested}

        def download(url, query, timeout, size, *, api_key=None, before_send=None):
            if before_send:
                before_send()
            if url.geturl() not in replies:
                return self.download(url, query, timeout, size, api_key=api_key)
            kind, data = replies[url.geturl()]
            self.calls.append(kind)
            return 200, json.dumps(dict(code=0, request_id="isolated", message="ok", data=data)).encode()

        self.enterContext(patch("tianshu.collection._download", download))
        for _ in range(len(requested)+1):
            self.assertEqual(self.cycle(), "waiting")
            self.at += timedelta(milliseconds=500)
            self.bodies["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.at.isoformat()
        return self.cycle()

    def _notice(self, guid, code="990099.SZ"):
        base = dict(seq="007+=", guid="unit", title="虚构公告")
        listing = dict(items=[dict(base, date=self.at.date().isoformat(), time="t1",
                                   pc_url="https://unit.example.invalid/n/1")], next_ctime="t1")
        detail = dict(base, guid=guid, summary=dict(items=[dict(title="解读", content="不保留正文")]))
        return self._news_supplements([("notice-list", dict(thscode=code), listing),
                                       ("notice-detail", dict(seq=base["seq"]), detail)])

    def test_excluded_stock_notices_do_not_require_a_quote_or_clear_risk_for_a_traded_stock(self):
        master = self.bodies["context"]["master"]
        master["known_at"] = self.at.isoformat()
        master["securities"]["SZ:stock:990098"] = dict(
            name="停牌甲", sector="测试板块", is_st=False, tradable=False, trade_status="suspended")
        row, = self.bodies["daily_inputs"]["snapshot"]["evidence"]
        del row["announcements"]
        self.assertEqual(self._notice("unit", "990098.SZ"), "new")
        self.assertEqual(self.cycle(), "complete")
        run, = list_runs(self.db, self.at)
        priced, = run["rows"]
        self.assertEqual((priced["entity_id"], priced["status"]), (A, "observe"))
        self.assertEqual(run["excluded"][0]["entity_id"], "SZ:stock:990098")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "notice-list", "notice-detail",
                                      "daily_inputs", "reference"])
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_no_trade_notice_detail_must_still_match_and_outside_symbols_stay_rejected(self):
        master = self.bodies["context"]["master"]
        master["known_at"] = self.at.isoformat()
        master["securities"]["SZ:stock:990098"] = dict(
            name="无成交甲", sector="测试板块", is_st=False, tradable=False, trade_status="no_trade",
            volume_shares=0, amount_cny=0, evidence_ref="unit-no-trade")
        for code, guid, state in (("990098.SZ", "unit", "new"), ("990098.SZ", "another", "rejected"),
                                  ("990097.SZ", "unit", "rejected")):
            with self.subTest(code=code, guid=guid):
                self.db = self.root / (code+guid+".sqlite")
                self.calls.clear()
                self.assertEqual(self._notice(guid, code), state)
                self.assertEqual("reference" in self.calls, state == "new")
                self.assertEqual(self.db.exists(), state == "new")

    def test_same_feed_cannot_claim_no_notices_then_ignore_a_reviewed_hard_risk(self):
        stock, = self.bodies["daily_inputs"]["snapshot"]["evidence"]
        stock["announcements"]["source"] = HOST
        self.assertEqual(self._notice("unit"), "rejected")
        self.assertNotIn("reference", self.calls)
        self.assertFalse(self.db.exists())
        # An independent review supplies the actual timestamp and classification.
        stock["announcements"]["items"].append(dict(
            entity_id=stock["entity_id"], title="虚构公告", published_at=self.at.isoformat(),
            known_at=self.at.isoformat(), blocked=True))
        self.at += timedelta(seconds=4)
        stock["known_at"] = self.at.isoformat()
        self.assertEqual(self.cycle(), "new")
        row, = list_runs(self.db, self.at)[0]["rows"]
        self.assertEqual(row["status"], "blocked")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "notice-list", "notice-detail",
                                      "daily_inputs", "daily_inputs", "reference"])

    def test_excluded_stock_is_not_priced_but_must_match_the_same_day_constituent_name(self):
        stocks = self.bodies["context"]["master"]["securities"]
        stocks["SZ:stock:990098"] = dict(name="停牌甲", sector="测试板块", is_st=False,
                                        tradable=False, trade_status="suspended")
        item = dict(name="另一只", thscode="990098.SZ", ticker="990098")
        group = dict(timestamp=int(self.at.timestamp())*1000, item=[item])
        result = self._news_supplements([("ths-stock-list", dict(thscode="886042.TI"), group)])
        self.assertEqual(result, "rejected")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "ths-stock-list", "daily_inputs"])
        self.assertFalse(self.db.exists())

    def test_notice_and_detail_cannot_disagree_before_the_close(self):
        self.assertEqual(self._notice("another"), "rejected")
        self.assertNotIn("reference", self.calls)
        self.assertFalse(self.db.exists())

    def test_notice_group_is_rechecked_on_resume_without_external_requests(self):
        self.failures["reference"] = TimeoutError()
        with patch("tianshu.ths_news.reconcile_batch"):
            self.assertEqual(self._notice("another"), "timeout")
        original = list(self.calls)
        self.failures.clear()
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle(), "rejected")
        self.assertEqual(self.calls, original)
        self.assertFalse(self.db.exists())

    def test_a_linked_title_is_not_an_official_event_or_clearance(self):
        self.assertEqual(self._notice("unit"), "new")
        from tianshu.events import public_events
        self.assertFalse(public_events(self.db, self.at, False))
        self.assertEqual(verify_archive(self.db)["runs"], 1)
        for item in (self.root/"runtime").glob("*.proof-*"):
            self.assertNotIn("不保留正文", item.read_text())

    def _disclosure(self, value):
        code = "990099.SZ"
        day = self.at.replace(hour=0, minute=0, second=0, microsecond=0)
        end = int(day.replace(month=6, day=30).timestamp()) * 1000
        row = dict(thscode=code, ticker=code[:6], fiscal_year=day.year, fiscal_period="Q2", period="quarterly",
                   currency="CNY", period_end_ms=end, report_date_ms=int(day.timestamp()) * 1000)
        query = dict(thscode=code, report=f"{day.year}-2")
        groups = [dict(ability=k, indicators=[]) for k in
                  ("growth", "profitability", "solvency", "operation", "cash-flow")]
        groups[1]["indicators"].append(dict(index_id="index_weighted_avg_roe", value="12"))
        stock, = self.bodies["daily_inputs"]["snapshot"]["evidence"]
        when = (self.at+timedelta(milliseconds=1500)).isoformat()
        payload = dict(entity_id=A, trade_date=stock["trade_date"], batch_id=self.plan["batch_id"],
                       known_at=when, recorded_at=when, observed_at=day.replace(hour=14).isoformat(),
                       field="roe_pct", value=value, unit="percent", upstream=HOST, evidence_ref="unit-report")
        stock["research"] = [dict(schema_version=0, source=HOST, quality="available", entity_id=A,
                                  source_time=when, received_time=when, payload=payload)]
        return self._news_supplements([
            ("income-statements", dict(thscode=code, period="quarterly"), dict(timestamp=end, item=[row])),
            ("financial-indicators", query, dict(query, abilities=groups))])

    def test_conflicting_percentage_does_not_enter_research(self):
        self.assertEqual(self._disclosure(13), "rejected")
        self.assertNotIn("reference", self.calls)
        self.assertFalse(self.db.exists())

    def test_matching_financial_receipts_allow_the_reviewed_input(self):
        self.assertEqual(self._disclosure(12), "new")
        self.assertEqual(self.cycle(), "complete")
        self.assertEqual(self.calls.count("financial-indicators"), 1)

    def test_supplement_can_pause_the_same_host_before_benchmark(self):
        self.assertEqual(self._calendar(limit=True), "rate_limit")
        self.at += timedelta(minutes=1)
        self.assertEqual(self.cycle(), "rate_limit")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "calendar"])

    def test_no_unknown_or_duplicate_supplement(self):
        from tianshu.ths_schedule import _queries
        entry = dict(kind="limit-up-pool", params=dict(date_ms="$midnight_ms"), evidence_ref="isolated")
        opts = dict(supplements=[entry])
        (_, params), = _queries(opts, self.at).values()
        self.assertIs(type(params["date_ms"]), int)
        for queries in ([entry, entry], [dict(entry, kind="unknown")], [dict(entry, evidence_ref="")]):
            with self.assertRaises(ValueError):
                _queries(dict(supplements=queries), self.at)

    def test_wrong_source_and_price_conflict_do_not_get_relabelled(self):
        route = self.plan["routes"]["reference"]
        with patch.dict(route, upstream=HOST), self.assertRaises(ValueError):
            self.cycle()
        self.assertFalse(self.calls)
        self.assertEqual(self.cycle(), "waiting")
        self.at += timedelta(seconds=1)
        self.failures["snapshot"] = 200, fixture("snapshot", [A], self.at, price=103, amount=10300000)
        self.assertEqual(self.cycle(), "rejected")
        self.assertFalse(self.db.exists())
        self.assertNotIn("reference", self.calls)

    def test_ambiguous_snapshot_time_cannot_complete_daily_or_repeat_history(self):
        self.assertEqual(self.cycle(), "waiting")
        self.at += timedelta(milliseconds=500)
        bad = fixture("snapshot", [A], self.at)
        bad["data"]["total"] = 8
        self.failures["snapshot"] = 200, bad
        stock = self.bodies["daily_inputs"]["snapshot"]["evidence"][0]
        stock["known_at"] = self.at.isoformat()
        self.assertEqual(self.cycle(), "rejected")
        self.assertFalse(self.db.exists())
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot"])
        self.assertEqual(Reader(self.db, self.plan, lambda: self.at).state["budgets"][HOST]["count"], 2)
        del self.failures["snapshot"]
        self.at += timedelta(seconds=4)
        stock["known_at"] = self.at.isoformat()
        self.assertEqual(self.cycle(), "new")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "snapshot", "daily_inputs", "reference"])
        self.assertEqual(list_runs(self.db, self.at)[0]["rows"][0]["status"], "eligible")

    def test_pre_upgrade_daily_with_a_batch_clock_is_rechecked_before_restart(self):
        self.assertEqual(self.cycle(), "waiting")
        self.at += timedelta(milliseconds=500)
        bad = fixture("snapshot", [A], self.at)
        bad["data"]["total"] = 8
        self.bodies["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.at.isoformat()
        self.failures.update(snapshot=(200, bad), reference=TimeoutError())
        # Reproduce the former singleton test. A valid receipt hash alone
        # cannot establish that the original clock belonged to this stock.
        with patch.object(ths, "_single_snapshot", return_value=True):
            self.assertEqual(self.cycle(), "timeout")
        self.assertIn("daily", Reader(self.db, self.plan, lambda: self.at).state["receipts"])
        self.failures.clear()
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle(), "rejected")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "daily_inputs", "reference"])
        self.assertFalse(self.db.exists())

    def test_pre_upgrade_intraday_bar_cannot_resume_from_a_receipt_digest(self):
        self.failures["daily"] = 200, fixture("daily", [A], self.at.replace(hour=14), batch=True)
        self.failures["reference"] = TimeoutError()
        with patch("tianshu.ths_schedule._unfinished_bar", return_value=False):
            self.assertEqual(self.cycle(), "waiting")
            self.at += timedelta(milliseconds=500)
            self.bodies["daily_inputs"]["snapshot"]["evidence"][0]["known_at"] = self.at.isoformat()
            self.assertEqual(self.cycle(), "timeout")
        self.failures.clear()
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle(), "rejected")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "daily_inputs", "reference"])
        self.assertFalse(self.db.exists())

    def test_resuming_a_cached_daily_reconciles_index_code_and_label_without_refetch(self):
        from tianshu import ths_market
        self.plan["financial_api"]["supplements"] = [
            dict(kind="index-snapshot", params=dict(thscodes="000001.SH"), evidence_ref="unit-index")]

        def download(url, query, timeout, size, *, api_key=None, before_send=None):
            if before_send:
                before_send()
            if url.geturl() != ENDPOINTS["index-snapshot"]:
                return self.download(url, query, timeout, size, api_key=api_key)
            self.calls.append("index")
            item = dict(thscode="000001.SH", ticker="000001", last_price=1009)
            data = dict(item=[item], total=1, timestamp=int(self.at.timestamp())*1000)
            return 200, json.dumps(dict(code=0, request_id="isolated", message="ok", data=data)).encode()

        self.enterContext(patch("tianshu.collection._download", download))
        snapshot = self.bodies["daily_inputs"]["snapshot"]
        base = snapshot["market"]["next_session"]
        proof = {k: v for k, v in base["payload"].items() if k not in ("calendar", "securities")}
        snapshot["market"]["context"] = dict(base, payload=dict(
            proof, membership_at=base["source_time"], sector_sizes={}, evidence_ref="synthetic-index",
            indexes=[dict(name="上证综指", close=1010, prior=1000, amount_cny=None)]))
        self.failures["reference"] = TimeoutError()
        self.assertEqual(self.cycle(), "waiting")
        with patch.object(ths_market, "reconcile"):
            for state in ("waiting", "timeout"):
                self.at += timedelta(milliseconds=500)
                snapshot["evidence"][0]["known_at"] = self.at.isoformat()
                self.assertEqual(self.cycle(), state)
        self.failures.clear()
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle(), "rejected")
        self.assertEqual(self.calls, ["context", "historical-batch", "snapshot", "index", "daily_inputs", "reference"])
        self.assertFalse(self.db.exists())

    def test_index_clock_replay_needs_the_original_total_and_does_not_refetch(self):
        from tianshu import ths_market
        from tianshu.facts import _utc
        from tianshu.ths_schedule import _queries, _supplement
        opts = self.plan["financial_api"]
        opts["supplements"] = [dict(kind="index-snapshot", params={"thscodes": "000300.SH"},
                                     evidence_ref="unit-index")]
        (key, (kind, query)), = _queries(opts, self.at).items()
        raw = dict(timestamp=int(self.at.timestamp()) * 1000, total=1,
                   item=[dict(thscode="000300.SH", ticker="000300", last_price=1010)])
        source = ths_market.parse(kind, query, raw, self.at)
        reader = Reader(self.db, self.plan, lambda: self.at)
        # Mapped supplements intentionally do not store the original body.
        # Verify both a current receipt and an older one without its count.
        def replay(name, verify, *, load):
            self.assertEqual(name, key)
            return verify(dict(kind=kind, request=key, result=source, at=_utc(self.at)), self.at)

        with patch.object(reader, "once", replay):
            self.assertEqual(_supplement(reader, key, kind, query)[2]["total"], 1)
            del source["total"]
            with self.assertRaises(ValueError):
                _supplement(reader, key, kind, query)
        self.assertFalse(self.calls)

    def test_ambiguous_intraday_snapshot_cannot_lend_its_time_to_a_fallback(self):
        from tests.test_auto_session import wire
        from tests.test_session import packet
        from tianshu.session_store import public_session
        data, rights, _ = seed()
        data["refresh"].update(batch_size=1, market_at=["10:20", "13:15"])
        target, = data["focus"]
        self.plan = live_profile("https://example.invalid/", data, rights)
        self.enable("primary")
        self.bodies["context"] = {k: rights[k] for k in ("calendar", "master")}
        alternate = wire(packet(target, "10:00:00", "trade", 103))
        alternate["source"], alternate["payload"]["upstream"] = "unit-fill", "unit-other"
        self.bodies["fallback"] = [alternate]
        for backup in (True, False):
            with self.subTest(backup=backup):
                self.db = self.root / f"intraday-{backup}.sqlite"
                self.calls.clear()
                if not backup:
                    del self.plan["routes"]["fallback"]
                clock = Clock("10:00:01")
                self.at = clock.time
                bad = fixture("snapshot", [target], self.at)
                bad["data"]["total"] = 8
                self.failures["snapshot"] = 200, bad
                stats = run(self.db, self.plan, clock=clock, once=True)["session"]
                self.assertEqual((stats["state"], stats["accepted"]), ("partial", int(backup)))
                row, = [s for s in public_session(self.db, clock(), False)["rows"] if s["entity_id"] == target]
                self.assertEqual(self.calls, ["context", "snapshot"] + (["fallback"] if backup else []))
                if backup:
                    self.assertEqual((row["price"], row["pct"], row["source"], row["source_time"]),
                                     ("103", "+3.00", "unit-fill", alternate["source_time"]))
                else:
                    self.assertEqual((row["price"], row["source_time"], row["fresh"]), (None, None, False))

    def test_server_delay_outlasts_retry_and_restarts_on_every_host_alias(self):
        from tianshu.collection import RequestPending

        def limited(url, *args, **kwargs):
            from http.client import HTTPMessage

            if url.hostname == "example.invalid":
                return self.download(url, *args, **kwargs)
            self.calls.append("delayed")
            raw = b'{"code":4001,"message":"rate_limited"}'
            with patch("tianshu.collection.HTTPSConnection") as client:
                response = client.return_value.getresponse.return_value.__enter__.return_value
                response.status, response.chunked = 429, False
                response.headers = HTTPMessage()
                response.headers["Retry-After"] = "29"
                response.headers["Content-Length"] = str(len(raw))
                response.headers["Content-Type"] = "application/json"
                response.getheader.side_effect = response.headers.get
                response.read.return_value = raw
                return _download(url, *args, **kwargs)

        with patch("tianshu.collection._download", limited):
            self.assertEqual(self.cycle(), "rate_limit")
        self.at += timedelta(seconds=15)
        reader = Reader(self.db, self.plan, lambda: self.at)
        with self.assertRaises(RequestPending) as wait:
            reader.request("daily", "daily")
        self.assertEqual(wait.exception.due, self.at + timedelta(seconds=14))
        self.assertEqual(self.calls.count("delayed"), 1)

    def test_daily_limited_and_permission_errors_survive_restart(self):
        for status, code, message in ((429, 4001, "daily_limited"), (403, 2004, "denied")):
            with self.subTest(code=code):
                self.db = self.root / (message+".sqlite")
                self.calls.clear()
                self.failures["daily"] = status, dict(code=code, message=message, data=None)
                self.assertIn(self.cycle(), ("rate_limit", "rejected"))
                self.at += timedelta(minutes=1)
                self.cycle()
                self.assertEqual(self.calls, ["context","historical-batch"])
                self.assertFalse(self.db.exists())

    def test_auction_assembly_never_becomes_an_official_open_or_timed_quote(self):
        from tianshu.ths_schedule import session_prices
        from tianshu.session import market_phase
        data, rights, _ = seed()
        data["refresh"]["batch_size"] = 1
        self.plan = live_profile("https://example.invalid/", data, rights)
        self.enable("primary")
        for stamp, stage in (("09:17:30","live"), ("09:25:30","final"), ("09:26:30","final")):
            self.at = Clock(stamp).time
            reader = Reader(self.db, self.plan, lambda: self.at)
            self.assertEqual(session_prices(reader, [A], market_phase(self.at)), [])
            self.assertEqual(reader.state["auction"][A]["stage"], stage)
        self.assertEqual(len(self.calls), 2)

    def auction_plan(self):
        data, rights, _ = seed()
        data["refresh"].update(batch_size=1, market_at=["10:20", "13:15"], focus_seconds=30, priority_seconds=10)
        self.plan = live_profile("https://example.invalid/", data, rights)
        self.enable("primary")
        self.bodies["context"] = dict(calendar=rights["calendar"], master=rights["master"])
        self.target, = data["focus"]

    def auction_cycle(self, stamp, kind=None):
        from tests.test_auto_session import wire
        from tests.test_session import packet
        from tianshu.session import market_phase
        from tianshu.session_store import public_session
        clock = Clock(stamp)
        self.at = clock.time
        self.calls.clear()
        self.bodies["context"]["calendar"]["phase"] = market_phase(self.at)
        if kind:
            evidence = wire(packet(self.target, stamp, kind, 103))
            evidence["source"], evidence["payload"]["upstream"] = "unit-fill", "unit-other"
            self.bodies["fallback"] = [evidence]
        stats = run(self.db, self.plan, clock=clock, once=True)["session"]
        return stats, public_session(self.db, clock(), False)

    def test_archive_only_auction_is_paced_without_tripping_the_opening_quote_circuit(self):
        self.auction_plan()
        self.plan["routes"].pop("fallback")
        for stamp, requests in (("09:15:02", 1), ("09:15:10", 0), ("09:15:12.2", 1), ("09:19:58", 1),
                                ("09:20:02", 1), ("09:24:59", 1), ("09:25:03", 1), ("09:25:36", 0),
                                ("09:29:59", 0), ("09:30:02", 1), ("14:57:01", 0)):
            with self.subTest(stamp=stamp):
                stats, view = self.auction_cycle(stamp)
                self.assertEqual(self.calls.count("snapshot"), requests)
                summary = view["last_refresh"]
                self.assertEqual(summary["circuits"]["primary"]["consecutive"], 0)
                self.assertFalse(stats["formal"] or summary["backoff"])
                if stamp < "09:30":
                    self.assertFalse(stats["accepted"] or any(r["auction"] or r["price"] for r in view["rows"]))
                    self.assertEqual(stats["state"], "partial")
                    if requests:
                        self.assertEqual(summary["batches"][0]["status"], "archive")
                elif stamp == "09:30:02":
                    self.assertEqual(stats["accepted"], 1)
                else:
                    self.assertEqual(stats["accepted"], 0)

    def test_native_daily_sweep_does_not_repeat_a_short_lived_snapshot(self):
        from tianshu.facts import _utc
        from tianshu.ths_schedule import session_prices
        data, rights, _ = seed()
        data["refresh"].update(batch_size=1, market_at=["10:00", "14:00"])
        self.plan = live_profile("https://example.invalid/", data, rights)
        self.enable("primary")
        start = Clock("10:00:00").time
        self.at = start + timedelta(seconds=5)
        reader = Reader(self.db, self.plan, lambda: self.at)
        reader.state["market_sweep"] = dict(at=_utc(start))
        session_prices(reader, [A], "上午连续竞价", sweep_at=start)
        self.at += timedelta(seconds=60)
        reader = Reader(self.db, self.plan, lambda: self.at)
        with self.assertRaisesRegex(ValueError, "本轮已预留"):
            session_prices(reader, [A], "上午连续竞价", sweep_at=start)
        self.assertEqual(self.calls, ["snapshot"])

    def test_live_auction_archive_allows_only_independently_timed_gap_filling(self):
        self.auction_plan()
        for at, expected in (("09:17:01", ["context", "snapshot", "fallback"]),
                             ("09:17:10", []), ("09:17:11.1", ["snapshot", "fallback"]),
                             ("14:57:01", ["context", "fallback"])):
            with self.subTest(at=at):
                stats, view = self.auction_cycle(at, "indicative")
                self.assertEqual(self.calls, expected)
                self.assertEqual(stats["accepted"], int("fallback" in expected))
                row, = [r for r in view["rows"] if r["entity_id"] == self.target]
                self.assertEqual((row["price"], row["source"], row["kind"]), ("103", "unit-fill", "indicative"))
                self.assertFalse(row["fresh"] or row["formal"] or row["pct"] or row["auction"].get("matched"))

    def test_auction_archive_cannot_starve_a_timed_fallback_or_respend_its_shared_subscription(self):
        for shared in (True, False):
            with self.subTest(shared=shared):
                self.db = self.root / f"auction-{shared}.sqlite"
                self.auction_plan()
                routes = self.plan["routes"]
                if shared:
                    routes["fallback"]["min_interval_ms"] = 11000
                    routes["moves"] = dict(routes["fallback"], url="https://example.invalid/moves")
                    self.bodies["moves"] = []
                    cases = (("09:17:01", ["context", "moves", "snapshot"]),
                             ("09:17:12.2", ["snapshot", "fallback"]))
                else:
                    routes["primary"]["min_interval_ms"] = 20000
                    cases = (("09:24:59", ["context", "snapshot", "fallback"]),
                             ("09:25:00.5", ["context", "fallback"]))
                for at, expected in cases:
                    kind = "indicative" if at < "09:25" else "matched"
                    stats, view = self.auction_cycle(at, kind)
                    self.assertEqual(self.calls, expected)
                    if "fallback" not in expected:
                        self.assertEqual(stats["state"], "waiting")
                        continue
                    self.assertEqual(stats["accepted"], 1)
                    row, = [r for r in view["rows"] if r["entity_id"] == self.target]
                    self.assertEqual((row["source"], row["kind"]), ("unit-fill", kind))
                    self.assertFalse(row["formal"])

    def test_native_wait_between_two_stocks_does_not_hide_a_new_move(self):
        from tests.test_auto_session import wire
        from tests.test_session import C, packet
        from tianshu.session_store import public_session
        data, rights, _ = seed()
        data.update(focus=[])
        data["refresh"].update(batch_size=1, market_at=["10:00", "14:00"])
        data["refresh"]["limits"]["market"] = 3
        self.plan = live_profile("https://example.invalid/", data, rights)
        self.enable("primary")
        del self.plan["routes"]["fallback"]
        self.plan["routes"]["moves"] = endpoint("https://example.invalid/moves", "unit-quote", "unit-origin")
        self.bodies.update(context={k: rights[k] for k in ("calendar", "master")}, moves=[])
        clock = Clock("10:00:01")
        self.at = clock.time
        self.assertEqual(run(self.db, self.plan, clock=clock, once=True)["session"]["state"], "waiting")
        move = wire(packet(C, "10:00:01.100", "move", "合成异动"))
        move["source"], move["payload"]["upstream"] = "unit-quote", "unit-origin"
        self.bodies["moves"] = [move]
        clock.time += timedelta(milliseconds=600)
        self.at = clock.time
        run(self.db, self.plan, clock=clock, once=True)
        self.assertEqual([r["price"] for r in public_session(self.db, clock(), False)["rows"]], ["102", None, "102"])
        self.assertEqual(self.calls, ["context", "moves", "snapshot", "moves", "snapshot"])

    def test_single_timed_snapshot_uses_the_shared_trade_totals_and_phase_end(self):
        from tianshu.ths_schedule import session_prices
        from contracts.observation import parse_timestamp
        data, rights, _ = seed()
        data["refresh"]["batch_size"] = 1
        self.plan = live_profile("https://example.invalid/", data, rights)
        self.enable("primary")
        self.at = Clock("14:56:58").time
        body = fixture("snapshot", [A], self.at)
        body["data"]["item"][0].update(name="合成样本", open_price=None)
        self.failures["snapshot"] = 200, body
        reader = Reader(self.db, self.plan, lambda: self.at)
        packet, = session_prices(reader, [A], "下午连续竞价")
        details = packet["payload"]["trade_detail"]
        self.assertEqual(details, dict(name="合成样本", volume=100000, volume_unit="share",
                                      amount=10200000, amount_unit="CNY", high_cny=102, low_cny=102))
        self.assertEqual(parse_timestamp(packet["payload"]["valid_until"]), Clock("14:57:00").time)
        self.assertEqual(self.calls, ["snapshot"])
