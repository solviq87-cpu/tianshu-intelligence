"""Local synthetic owner-only review lifecycle. The dispatch substitute is in memory."""

from contextlib import closing
from datetime import timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tianshu.archive import _transaction, backup, save
from tianshu.outbox import _transition, capture_reviews, check_outbox, public_outbox, record_change
from tianshu.pipeline import analyze
from tests.test_workbench import AS_OF, fixture


def _exercise(con, signal, version, operation, now, policy=None, *, proof=None):
    """No real authorization, receipt, address or transport is used here."""
    if any(row[2] for row in con.execute("PRAGMA database_list")):
        raise ValueError("通知演练仅允许隔离内存事务")

    def test_channel(p):
        if p and p.get("channel") in ("test-private-a", "test-private-b"):
            return p | {"channel": "owner:" + p["channel"][-1]*64}
        return p
    return _transition(con, signal, version, operation, now, test_channel(policy), proof=test_channel(proof))


class OutboxTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "local.sqlite"
        data, ref, permit = fixture("daily")
        self.run_data = analyze(data, ref, AS_OF, permit)
        self.key = self.run_data["rows"][0]["signal_id"]
        self.later = AS_OF + timedelta(seconds=1)
        self.end = AS_OF + timedelta(hours=1)

    def prepare(self):
        save(self.db, self.run_data, AS_OF)
        with _transaction(self.db, AS_OF) as (con, instant):
            capture_reviews(con, instant)

    def memory_copy(self, src=None):
        copy = sqlite3.connect(":memory:")
        self.addCleanup(copy.close)
        if src is None:
            self.prepare()
            with closing(sqlite3.connect(self.db)) as db:
                db.backup(copy)
        else:
            src.backup(copy)
        copy.execute("PRAGMA foreign_keys=ON")
        return copy

    def exercise(self, con, operation, *, version=1, at=AS_OF, policy=None, proof=None):
        auth = dict(new_private_binding=True, owner_approved=True, signal_id=self.key, version=version,
                    channel="test-private-a", valid_until=self.end.isoformat(), quiet=False, daily_limit=1)
        with con:
            con.execute("BEGIN IMMEDIATE")
            return _exercise(con, self.key, version, operation, at, auth | (policy or {}), proof=proof)

    def test_review_migration_aggregation_and_privacy(self):
        self.prepare()
        self.prepare()
        data, ref, grant = fixture("historical")
        save(self.db, analyze(data, ref, AS_OF, grant), AS_OF)
        self.assertFalse(public_outbox(self.db, AS_OF, True)["items"])
        view = public_outbox(self.db, AS_OF, False)
        item, = view["items"]
        self.assertFalse(view["enabled"])
        self.assertEqual((item["signal_id"], item["version"], item["state"]), (self.key, 1, "待审核"))
        self.assertNotIn("private-test", json.dumps(view))
        self.assertEqual(sum(s["hit"] for s in self.run_data["rows"][0]["rules"]), 5)
        self.assertFalse(public_outbox(self.db, AS_OF - timedelta(seconds=1), False)["items"])
        with _transaction(self.db, AS_OF) as (con, _):
            with self.assertRaisesRegex(ValueError, "内存"):
                _exercise(con, self.key, 1, "approve", AS_OF)
        for clock in (self.end, AS_OF):
            self.assertEqual(public_outbox(self.db, clock, False)["items"][0]["state"], "已过期")

    def test_change_is_atomic_idempotent_and_has_a_new_version(self):
        self.prepare()
        def change(kind, ref):
            with _transaction(self.db, self.later) as (con, _):
                return record_change(con, self.key, kind, ref, self.later.isoformat(), self.later)
        with self.assertRaisesRegex(ValueError, "合成取消"):
            with _transaction(self.db, self.later) as (con, _):
                record_change(con, self.key, "review", "test-suppression", self.later, self.later)
                raise ValueError("合成取消")
        for kind, ref, expected in (("risk", "test-first", 2), ("risk", "test-first", 2),
                                    ("risk", "test-second", 3), ("correction", "test-fix", 4),
                                    ("withdrawal", "test-withdraw", 5)):
            self.assertEqual(change(kind, ref), expected)
        with self.assertRaises(ValueError):
            change("recovery", "test-first")
        items = public_outbox(self.db, self.later, False)["items"]
        self.assertEqual([r["version"] for r in items], [5, 4, 3, 2, 1])
        self.assertEqual([r["state"] for r in items], ["待审核", "已撤回", "已被更新", "已被更新", "已被更新"])
        self.assertNotIn("test-first", json.dumps(items))
        self.assertNotIn("待审核", [r["state"] for r in public_outbox(self.db, AS_OF, False)["items"]])
        self.assertEqual(change("review", "test-suppression"), 6)
        self.assertEqual(public_outbox(self.db, self.later, False)["items"][0]["state"], "暂停待核")
        restored = self.db.with_name("copy.sqlite")
        backup(self.db, restored)
        self.assertEqual(public_outbox(restored, self.later, False), public_outbox(self.db, self.later, False))
        with _transaction(restored, self.end) as (con, _):
            self.assertIsNone(record_change(con, self.key, "risk", "too-late", self.end, self.end))
        with self.assertRaises(ValueError):
            with _transaction(restored, self.end) as (con, _):
                con.execute("DELETE FROM notice_jobs WHERE event=1")
                check_outbox(con)

    def test_daily_events_share_the_transaction_and_original_job(self):
        from tests.test_events import event_fixture, revision
        from tianshu.events import ingest_events, public_events
        self.prepare()
        data, grant = event_fixture(self.run_data)
        first = data["events"][0]
        when = AS_OF + timedelta(minutes=1)
        with self.assertRaises(ValueError):
            ingest_events(self.db, data | {"events": [first, first | {"sector": "其他板块"}]}, grant, when)
        self.assertFalse(public_events(self.db, when, False))
        self.assertEqual(len(public_outbox(self.db, when, False)["items"]), 1)
        second = revision(first, "two", "correct", "unknown", "澄清中")
        third = revision(second, "three", "withdraw", "unknown", "撤回说明")
        fourth = revision(third, "four", "resolve", "resolved", "正式解除")
        data["events"].extend([second, third, fourth])
        self.assertEqual(ingest_events(self.db, data, grant, when), 4)
        self.assertEqual(ingest_events(self.db, data, grant, when), 0)
        view = public_outbox(self.db, when, False)
        self.assertEqual([i["kind"] for i in view["items"]],
                         ["风险解除", "关联撤回", "关联更正", "风险变化", "首次入选"])
        self.assertEqual({i["signal_id"] for i in view["items"]}, {self.key})
        self.assertFalse(view["enabled"])
        self.assertNotIn("private-", json.dumps(view))
        self.assertTrue(all(i["last_state"] is None for i in view["items"]))

    def test_no_duplicate_claim_on_restart_or_unknown_result(self):
        con = self.memory_copy()
        for key, value in (("owner_approved", False), ("new_private_binding", False),
                           ("channel", "public"), ("signal_id", "unrelated"), ("version", 3)):
            self.assertEqual(self.exercise(con, "approve", policy={key: value}), "未授权")
        self.assertEqual(self.exercise(con, "approve"), "已入队")
        for patch, state in (({"quiet": True}, "静默"), ({"daily_limit": 0}, "额度不足"),
                             ({"owner_approved": False}, "未授权"),
                             ({"channel": "test-private-b"}, "授权目标已改变")):
            self.assertEqual(self.exercise(con, "claim", policy=patch), state)
        self.assertEqual(self.exercise(con, "claim"), "本次占用")
        restarted = self.memory_copy(con)
        self.assertEqual(self.exercise(restarted, "claim"), "派发中")
        self.assertEqual(self.exercise(restarted, "unknown"), "状态未知")
        self.assertEqual(self.exercise(restarted, "claim"), "状态未知")
        self.assertEqual(self.exercise(restarted, "accepted"), "网关受理")
        with self.assertRaises(ValueError):
            self.exercise(restarted, "receipt")
        proof = dict(owner_confirmed=True, signal_id=self.key, channel="test-private-a",
                     version=1, reference="test-owner-receipt")
        with self.assertRaises(ValueError):
            self.exercise(restarted, "receipt", proof=proof | {"version": 2})
        self.assertEqual(self.exercise(restarted, "receipt", proof=proof), "实收证据已核")
        self.assertEqual(public_outbox(self.db, AS_OF, False)["items"][0]["state"], "待审核")

    def test_revoked_version_quota_failure_and_expiry(self):
        con = self.memory_copy()
        self.assertEqual(self.exercise(con, "approve"), "已入队")
        with con:
            con.execute("BEGIN IMMEDIATE")
            record_change(con, self.key, "risk", "alert", AS_OF, AS_OF)
        self.assertEqual(self.exercise(con, "claim"), "版本已变更或资格待核")
        self.assertEqual(self.exercise(con, "approve", version=2), "已入队")
        self.assertEqual(self.exercise(con, "claim", version=2), "本次占用")
        self.assertEqual(self.exercise(con, "failed", version=2), "失败")
        self.assertEqual(self.exercise(con, "claim", version=2), "失败")
        with con:
            con.execute("BEGIN IMMEDIATE")
            record_change(con, self.key, "recovery", "recovered", AS_OF, AS_OF)
        self.assertEqual(self.exercise(con, "approve", version=3), "已入队")
        self.assertEqual(self.exercise(con, "claim", version=3), "额度不足")
        self.assertEqual(self.exercise(con, "claim", at=self.end, version=3), "已过期")
        self.assertEqual(self.exercise(con, "claim", version=3), "已过期")
