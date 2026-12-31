"""Only invented responses and local HTTP, not market requests."""
from datetime import timedelta
from email.message import Message
import json
import secrets
from unittest import TestCase
from unittest.mock import patch

from tests import test_basic_quotes as basic
from tests.test_session import A, B
from tianshu.collection import _download, validate
from tianshu.tickflow import URL, query_for, read_quote


class TickFlowTests(TestCase):
    primary = basic.HintTests.primary
    tick = basic.HintTests.tick

    def setUp(self):
        basic.HintTests.setUp(self)
        self.ashare = {name: self.routes.pop(name) for name in ("quote_hint", "breadth_hint")}
        self.plan["sources"].extend(["TickFlow", "api.tickflow.org"])
        self.routes["tickflow_hint"] = dict(url=URL, source="TickFlow", upstream="api.tickflow.org",
            format="tickflow-quotes", daily_limit=20, min_interval_ms=6000)
        self.key = self.db.parent/"fake-key"
        self.key.touch(mode=0o600)
        self.secret = secrets.token_hex(24)
        self.key.write_text(self.secret)
        self.plan["tickflow_api"] = dict(key_file=str(self.key))
        self.plan["timeout_ms"] = 6000
        self.plan["intraday"]["tick_seconds"] = 5
        self.plan["intraday"]["refresh"]["focus_seconds"] = 30
        self.requests = []
        self.status = 200
        self.overrides = {}
        self.enterContext(patch("tianshu.collection._download", self.download))

    def response(self):
        timestamp = int((self.clock()-timedelta(seconds=2)).timestamp()*1000)
        row = dict(symbol=query_for([B])["symbols"], region="CN", last_price=101, prev_close=100,
                   open=100, high=102, low=99, volume=10, amount=101000, timestamp=timestamp,
                   ext=dict(type="cn_equity",name="合成乙", change_amount=1, change_pct=.01, turnover_rate=.03))
        row.update(self.overrides)
        return dict(data=[row])

    def download(self, url, query, timeout, limit, **kwargs):
        if url.geturl() != URL:
            self.assertNotEqual(url.hostname, "api.tickflow.org")
            self.assertNotIn("api_key", kwargs)
            return _download(url, query, timeout, limit, **kwargs)
        self.requests.append(query)
        kwargs.pop("before_send")()
        self.assertEqual(kwargs, dict(api_key=self.secret, hint=True))
        self.assertEqual(query, query_for([B]))
        self.assertLessEqual(timeout, 5)
        response = self.response()
        self.reported_ms = response["data"][0]["timestamp"]
        return self.status, json.dumps(response).encode()

    def test_real_scheduler_display_only_and_cooldown(self):
        job, view = self.tick()
        self.assertEqual(job["hint_received"], 1)
        row = next(r for r in view["rows"] if r["entity_id"] == B)
        self.assertEqual(row["basic"]["value"], "101")
        self.assertEqual(row["basic"]["source"], "TickFlow")
        from datetime import datetime
        stamp = datetime.fromisoformat(row["basic"]["vendor_time"])
        received = datetime.fromisoformat(row["basic"]["received_time"])
        self.assertEqual(stamp, datetime.fromtimestamp(self.reported_ms / 1000, stamp.tzinfo))
        self.assertLessEqual(timedelta(seconds=2), received-stamp)
        self.assertLessEqual(received, self.clock.time)
        self.assertEqual(row["basic"]["pct"], "+1.00")
        self.assertEqual(row["basic"]["volume_lots"], "10")
        self.assertIsNone(row["price"])
        self.assertIsNone(row["source_time"])
        self.assertFalse(row["formal"] or row["timely"])
        self.tick(10)
        self.assertEqual(len(self.requests), 1)
        self.tick(20)
        self.assertEqual(len(self.requests), 2)
        for f in self.db.parent.rglob("*"):
            if f.is_file() and f != self.key:
                self.assertNotIn(self.secret.encode(), f.read_bytes())

    def test_denied_pauses_and_does_not_publish(self):
        self.status = 403
        job, view = self.tick()
        self.assertEqual(job["hint_received"], 0)
        row = next(r for r in view["rows"] if r["entity_id"] == B)
        self.assertFalse(row.get("basic"))
        self.tick(60)
        self.assertEqual(len(self.requests), 1)

    def test_denial_with_retry_after_pauses_today_and_preserves_longer_hold(self):
        from tianshu.collection import Reader, RequestPending
        self.plan["valid_until"] = (self.clock() + timedelta(days=2)).isoformat()
        for status, seconds in ((401, 10), (403, 90000)):
            with self.subTest(status=status), patch("tianshu.collection._download", _download), \
                    patch("tianshu.collection.HTTPSConnection") as make:
                db = self.db.with_name(f"{status}.sqlite")
                client = make.return_value
                res = client.getresponse.return_value.__enter__.return_value
                res.status, res.chunked = status, False
                res.headers = Message()
                res.headers["Content-Type"] = "application/json"
                res.headers["Content-Length"] = "2"
                res.headers["Retry-After"] = str(seconds)
                res.getheader = res.headers.get
                res.read.return_value = b"{}"

                def request():
                    Reader(db, self.plan, self.clock).request("tickflow_hint", "intraday",
                        phase="上午连续竞价", entity_id=[B], _hint_deadline=self.clock()+timedelta(seconds=5))

                with self.assertRaises(ConnectionRefusedError):
                    request()
                self.clock.time += timedelta(seconds=60)
                with self.assertRaises(ConnectionRefusedError):
                    request()
                usage = Reader(db, self.plan, self.clock).state["budgets"]["tickflow"]
                self.assertEqual(usage["paused"], "denied")
                if seconds > 86400:
                    self.clock.time += timedelta(days=1)
                    with self.assertRaises(RequestPending) as wait:
                        request()
                    self.assertTrue(wait.exception.limited)
                self.assertEqual(client.request.call_count, 1)

    def test_invalid_identity_wrong_day_halted_and_stale_cannot_display(self):
        for overrides in (dict(symbol="600000.SH"), dict(session="halted"), dict(region="HK"),
                          dict(timestamp=0), dict(timestamp=int(self.clock().timestamp()*1000)+10000),
                          dict(timestamp=int((self.clock()-timedelta(minutes=2)).timestamp()*1000)),
                          dict(prev_close=99), dict(volume=-1)):
            self.overrides = overrides
            payload = self.response()
            stock = self.replies["context"]["master"]["securities"][B]
            with self.assertRaises(ValueError):
                read_quote(payload, json.dumps(payload).encode(), self.clock(),
                           self.clock().date().isoformat(), entity=B, stock=stock)

    def test_wrong_endpoint_or_role_and_unbounded_quota_refused(self):
        validate(self.plan)
        for invalid in (dict(url="https://example.invalid/v1/quotes"),
                        dict(min_interval_ms=5999), dict(daily_limit=2401)):
            with patch.dict(self.routes["tickflow_hint"], invalid), self.assertRaises(ValueError):
                validate(self.plan)
        with patch.dict(self.routes, primary=self.routes["tickflow_hint"]), self.assertRaises(ValueError):
            validate(self.plan)
        missing = self.plan.pop("tickflow_api")
        with self.assertRaises(ValueError):
            validate(self.plan)
        self.plan["tickflow_api"] = missing
        self.assertFalse(self.requests)

    def test_short_idle_budget_never_attempts(self):
        self.plan["intraday"]["tick_seconds"] = 1
        job, _ = self.tick()
        self.assertFalse(self.requests)
        self.assertEqual(job["hint_received"], 0)

    def test_optional_feeds_coexist_and_other_provider_cooldown_does_not_block(self):
        self.routes.update(self.ashare)
        # AShare broad hint runs first; TickFlow is not blocked by its quota.
        self.assertEqual(self.tick()[0]["hint_received"], 1)
        self.assertFalse(self.requests)
        self.assertEqual(self.tick(10)[0]["hint_received"], 1)
        self.assertEqual(len(self.requests), 1)

    def test_live_observation_prevents_duplicate_and_downgrade_but_allows_fallback(self):
        self.routes.update(self.ashare)
        self.routes["tickflow_hint"]["daily_limit"] = 2
        self.replies["v1/quote"]["data"][0]["last"] = "100"
        self.tick()  # distribution
        for seconds, received in ((10, 1), (21, 0), (9, 1)):
            job, view = self.tick(seconds)
            row = next(r for r in view["rows"] if r["entity_id"] == B)
            self.assertEqual(job["hint_received"], received)
            self.assertEqual((row["basic"]["source"], row["basic"]["value"]), ("TickFlow", "101"))
            self.assertFalse(row["formal"] or row["timely"])
        self.assertNotIn("v1/quote", [k for k, _ in self.calls])
        _, view = self.tick(30)
        row = next(r for r in view["rows"] if r["entity_id"] == B)
        self.assertEqual((row["basic"]["source"], row["basic"]["value"]), ("AShareAPI", "100"))
        self.assertEqual(len(self.requests), 2)

    def test_covered_stock_does_not_block_another_gap_or_its_own_upgrade(self):
        from tianshu.auto_session import _hint
        from tianshu.collection import Reader
        self.routes["quote_hint"] = self.ashare["quote_hint"]
        reader = Reader(self.db, self.plan, self.clock)
        rows = [dict(entity_id=key, status="缺失", focus=True) for key in (B, A)]
        active = {B: {"source": "TickFlow"}}
        # Even a new reader must not re-request an already covered stock.
        self.assertIsNone(_hint(reader, rows[:1], {}, active_hints=active,
                                tick_deadline=self.clock()+timedelta(seconds=5)))
        # Insufficient HTTPS budget. Only A needs a local time-free quote.
        hint = _hint(reader, rows, {}, active_hints=active, tick_deadline=self.clock()+timedelta(seconds=1))
        self.assertEqual((hint[0], hint[-1]), ("quote", A))
        # A live low-frequency observation on B still permits a faster upgrade.
        hint = _hint(reader, rows[:1], {}, active_hints={B: {"source": "AShareAPI"}},
                     tick_deadline=self.clock()+timedelta(seconds=5))
        self.assertEqual((hint[0], hint[-1]), ("tickflow-quotes", B))

    def test_upstream_backoff_survives_restart_and_never_replays_request(self):
        from tianshu.collection import _Limited, Reader, RequestPending
        reader = Reader(self.db, self.plan, self.clock)
        now = self.clock()
        with patch("tianshu.collection._download", side_effect=_Limited("120")) as get:
            with self.assertRaises(ConnectionRefusedError):
                reader.request("tickflow_hint", "intraday", phase="上午连续竞价", entity_id=[B],
                               _hint_deadline=now+timedelta(seconds=5))
            self.assertEqual(get.call_count, 1)
            self.clock.time += timedelta(seconds=40)
            reader = Reader(self.db, self.plan, self.clock)
            with self.assertRaises(RequestPending) as error:
                reader.request("tickflow_hint", "intraday", phase="上午连续竞价", entity_id=[B],
                               _hint_deadline=self.clock()+timedelta(seconds=5))
            self.assertTrue(error.exception.limited)
            self.assertEqual(get.call_count, 1)
        self.assertEqual(reader.state["budgets"]["tickflow"]["count"], 1)
