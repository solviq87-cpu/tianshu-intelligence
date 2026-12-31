"""Only invented responses and local HTTP, not market requests."""
from datetime import timedelta
import json
import secrets
from unittest import TestCase
from unittest.mock import patch

from tests import test_basic_quotes as basic
from tests.test_session import B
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
        self.assertEqual(kwargs, dict(api_key=self.secret, hint=True))
        self.assertEqual(query, query_for([B]))
        self.assertLessEqual(timeout, 5)
        return self.status, json.dumps(self.response()).encode()

    def test_real_scheduler_display_only_and_cooldown(self):
        job, view = self.tick()
        self.assertEqual(job["hint_received"], 1)
        row = next(r for r in view["rows"] if r["entity_id"] == B)
        self.assertEqual(row["basic"]["value"], "101")
        self.assertEqual(row["basic"]["source"], "TickFlow")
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
