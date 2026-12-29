"""Disposable owner, synthetic daily fixtures, and an in-memory gateway only."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_events import event_fixture, revision
from tests.test_feishu import APP, SECRET, TOKEN, USER
from tests.test_workbench import AS_OF, fixture
from tianshu import delivery, feishu, owner
from tianshu.archive import backup, save
from tianshu.events import ingest_events
from tianshu.maintenance import status
from tianshu.notice_binding import active_binding, binding_terms, replace_binding
from tianshu.outbox import public_outbox
from tianshu.pipeline import analyze, _fingerprint
from tianshu.web import public_runs


def terms(now):
    return dict(no_added_cost=True, private_delivery_allowed=True, new_owner_only_app=True,
                daily_limit=2, valid_until=(now + timedelta(hours=1)).isoformat(), quiet_hours=[],
                evidence_ref="private-unit-evidence")


class DeliveryTests(TestCase):
    def setUp(self):
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("本例须离线")))
        self.enterContext(patch.object(feishu, "HTTPSConnection", side_effect=AssertionError("本例须离线")))
        self.auth = self.enterContext(patch.object(feishu, "authenticate", return_value=TOKEN))
        self.send = self.enterContext(patch.object(feishu, "send_text", return_value=dict(
            operation="accepted", code=0, message_ref="b"*64, response_digest="c"*64)))
        self.db = Path(self.enterContext(TemporaryDirectory())) / "business.sqlite"
        self.now = AS_OF + timedelta(seconds=3)
        self.password = secrets.token_urlsafe(20)
        self.recovery = owner.initialize(self.db, self.password, AS_OF)
        data, ref, scope = fixture("daily")
        self.run_data = analyze(data, ref, AS_OF, scope)
        save(self.db, self.run_data, AS_OF)
        self.selection = self.run_data["trade_date"], self.run_data["rows"][0]["entity_id"], 1

    def clock(self):
        self.now += timedelta(milliseconds=100)
        return self.now

    def confirm(self, action, key):
        return owner.challenge(self.db, self.password, "notice_" + action, key, self.now)

    def bind(self, **updates):
        spec = terms(self.now) | updates
        target = _fingerprint(binding_terms(spec, APP, USER, self.now))
        replace_binding(self.db, spec, APP, USER, self.confirm("bind", target), self.now)

    def approve(self):
        notice = delivery.preview(self.db, self.selection, APP, USER, self.now)
        return notice["target"], self.confirm("send", notice["target"])

    def dispatch(self, args):
        return delivery.dispatch(self.db, self.selection, APP, USER, SECRET, *args, self.clock)

    def witness(self):
        return self.send.call_args.args[2].split("实收核对码 ")[1][:20]

    def receipt(self, witness):
        key = delivery.receipt_target(self.selection, witness)
        delivery.confirm_receipt(self.db, self.selection, witness, self.confirm("receipt", key), self.clock())

    def view(self):
        return public_outbox(self.db, self.now, False)

    def test_single_approval_personal_confirmation_and_recovery(self):
        self.assertFalse(self.view()["enabled"])
        self.bind()
        args = self.approve()
        self.assertEqual(self.dispatch(args), "网关受理")
        with self.assertRaises(ValueError):
            self.dispatch(args)
        with self.assertRaises(ValueError):
            self.approve()
        self.assertEqual(self.send.call_count, 1)
        token, recipient, body, uuid = self.send.call_args.args
        self.assertEqual((token, recipient), (TOKEN, USER))
        self.assertLessEqual(len(uuid), 50)
        self.assertNotIn("private-", body)
        self.assertIn("第 1 版", body)
        self.assertEqual(self.view()["items"][0]["state"], "网关受理")
        with self.assertRaises(ValueError):
            self.receipt("f" * 20 if self.witness() != "f" * 20 else "0" * 20)
        self.receipt(self.witness())
        view = self.view()
        self.assertEqual(view["items"][0]["state"], "实收证据已核")
        detail, = public_runs(self.db, self.now, False, focus="latest")
        self.assertEqual(detail["rows"][0]["notification"], view["items"][0]["state"])
        with self.assertRaises(ValueError):
            self.receipt(self.witness())
        measured = status(self.db, self.now, False)["stages"]
        self.assertEqual(measured["dispatch_to_gateway"]["p50_ms"], 100)
        self.assertGreater(measured["gateway_to_confirmation"]["p95_ms"], 0)
        copy = self.db.with_name("restored.sqlite")
        backup(self.db, copy)
        restored = public_outbox(copy, self.now, False)
        self.assertFalse(restored["enabled"])
        self.assertTrue(view["enabled"])
        self.assertEqual(view["items"], restored["items"])
        for item in (TOKEN, USER, SECRET, APP, self.password, self.witness(), "private-unit-evidence"):
            self.assertNotIn(item, json.dumps(view))
            for file in self.db.parent.rglob("*"):
                if file.is_file():
                    self.assertNotIn(item.encode(), file.read_bytes())
        with closing(sqlite3.connect(copy)) as con, con:
            con.execute("DELETE FROM notice_steps WHERE stage='outcome'")
        with self.assertRaises(ValueError):
            backup(copy, copy.with_suffix(".bad"))

    def test_owner_audit_stops_repeat_after_restoring_a_preclaim_business_copy(self):
        self.bind()
        earlier = self.db.with_name("prior.sqlite")
        backup(self.db, earlier)
        self.assertEqual(self.dispatch(self.approve()), "网关受理")
        earlier.replace(self.db)  # isolated temporary business file only, same owner vault
        self.assertEqual(self.view()["items"][0]["state"], "已占用，结果待核")
        self.assertEqual(public_runs(self.db, self.now, False)[0]["rows"][0]["notification"], "已占用，结果待核")
        with self.assertRaisesRegex(ValueError, "已占用"):
            self.approve()
        self.auth.assert_called_once()
        self.send.assert_called_once()

    def test_window_target_quiet_and_revocation_precede_network(self):
        for update in (dict(no_added_cost=False), dict(daily_limit=True), dict(new_owner_only_app=False),
                       dict(private_delivery_allowed=False), dict(quiet_hours=[["23:70", "07:30"]])):
            with self.assertRaises(ValueError):
                self.bind(**update)
        self.bind(quiet_hours=[["15:00", "08:00"]])
        with self.assertRaisesRegex(ValueError, "静默"):
            self.approve()
        key = active_binding(self.db, self.now)["revision"]
        replace_binding(self.db, None, None, None, self.confirm("unbind", key), self.now)
        self.bind()
        with self.assertRaises(ValueError):
            delivery.preview(self.db, self.selection, APP, "ou_"+"Y"*32, self.now)
        approval = self.approve()
        owner.recover(self.db, self.recovery, secrets.token_urlsafe(24), self.now)
        self.assertIsNone(active_binding(self.db, self.now))
        with self.assertRaises(ValueError):
            self.dispatch(approval)
        self.auth.assert_not_called()
        self.send.assert_not_called()

    def test_previous_signal_chain_updates_only_the_live_review_once(self):
        old_time = AS_OF - timedelta(days=2)
        data, ref, scope = fixture("daily", day=old_time.date().isoformat())
        old = analyze(data, ref, old_time, scope)
        save(self.db, old, old_time)
        batch, rights = event_fixture(old)
        first, = batch["events"]
        first.update(impact="catalyst")
        ingest_events(self.db, batch, rights, old_time + timedelta(seconds=3))
        self.bind()
        approved = self.approve()
        risk = revision(first, "revised", "correct", "risk", "虚构官方更正")
        risk.update(published_at=AS_OF.isoformat(), received_time=self.now.isoformat(), known_at=self.now.isoformat())
        update = batch | {"events": [risk]}
        self.assertEqual(ingest_events(self.db, update, rights, self.clock()), 1)
        self.assertEqual(ingest_events(self.db, update, rights, self.clock()), 0)
        with self.assertRaises(ValueError):
            self.dispatch(approved)
        self.send.assert_not_called()
        self.auth.assert_not_called()
        current, grant = event_fixture(self.run_data)
        with self.assertRaisesRegex(ValueError, "重复"):
            ingest_events(self.db, current, grant, self.clock())
        versions = self.view()["items"]
        self.assertEqual(versions[0]["origin"]["signal_id"], old["rows"][0]["signal_id"])
        self.assertEqual(versions[0]["origin"]["event_id"], "revised")
        self.assertEqual([(v["kind"], v["state"]) for v in versions],
                         [("关联更正", "待审核"), ("首次入选", "已被更新"), ("首次入选", "已过期")])
        self.selection = (*self.selection[:2], 2)
        self.assertEqual(self.dispatch(self.approve()), "网关受理")
        self.assertIn("关联更正", self.send.call_args.args[2])
        self.assertNotIn("虚构官方更正", self.send.call_args.args[2])
        self.now += timedelta(seconds=10)
        release = revision(risk, "resolved", "resolve", "resolved", "虚构官方解除")
        ingest_events(self.db, batch | {"events": [release]}, rights, self.now)
        latest = self.view()["items"][0]
        self.assertEqual((latest["trade_date"], latest["kind"], latest["version"]),
                         (self.selection[0], "风险解除", 3))
        self.send.assert_called_once()
        backup(self.db, self.db.with_suffix(".copy"))

    def test_risk_supersedes_opportunity_between_authentication_and_claim(self):
        self.bind()
        def change(*_):
            ingest_events(self.db, *event_fixture(self.run_data), self.clock())
            return TOKEN
        self.auth.side_effect = change
        with self.assertRaisesRegex(ValueError, "已变更"):
            self.dispatch(self.approve())
        self.send.assert_not_called()
        self.auth.side_effect = None
        self.selection = (*self.selection[:2], 2)
        self.assertEqual(self.dispatch(self.approve()), "网关受理")
        self.assertIn("风险变化", self.send.call_args.args[2])
        self.assertNotIn("合成公告", self.send.call_args.args[2])

    def test_expired_preview_alone_closes_an_opportunity_across_clock_rollback(self):
        self.bind()
        end = datetime.fromisoformat(self.run_data["expires_at"])
        with self.assertRaisesRegex(ValueError, "过期"):
            delivery.preview(self.db, self.selection, APP, USER, end)
        with self.assertRaisesRegex(ValueError, "过期"):
            self.approve()
        self.assertEqual(self.view()["items"][0]["state"], "已过期")
        self.auth.assert_not_called()
        self.send.assert_not_called()

    def test_earlier_event_rights_expire_only_the_linked_version_during_authentication(self):
        self.bind()
        batch, permit = event_fixture(self.run_data)
        until = self.now + timedelta(milliseconds=200)
        permit["valid_until"] = until.astimezone(timezone.utc).isoformat()
        ingest_events(self.db, batch, permit, self.now)
        for focus in ("latest", None):
            view = public_runs(self.db, self.now, False, focus=focus)[0]
            self.assertEqual(view["refresh_after_ms"], 200)
            self.assertEqual(view["expires_at"], self.run_data["expires_at"])
            self.assertFalse(view["expired"])
        self.selection = (*self.selection[:2], 2)
        notice = delivery.preview(self.db, self.selection, APP, USER, self.now)
        self.assertEqual(datetime.fromisoformat(notice["end"]), until)
        with self.assertRaisesRegex(ValueError, "失效"):
            self.dispatch(self.approve())
        self.auth.assert_called_once()
        self.send.assert_not_called()
        self.now = until - timedelta(microseconds=1)
        with self.assertRaisesRegex(ValueError, "过期"):
            self.approve()
        current = self.view()["items"][0]
        self.assertEqual((current["state"], datetime.fromisoformat(current["expires_at"])), ("已过期", until))
        self.assertNotIn("valid_until", current["origin"])
        copy = self.db.with_suffix(".copy")
        backup(self.db, copy)
        self.assertEqual(public_outbox(copy, self.now, False)["items"][0]["state"], "已过期")
        frozen = public_runs(copy, self.now, False)[0]
        self.assertFalse(frozen["expired"])
        self.assertGreater(frozen["refresh_after_ms"], 200)
        self.assertEqual(frozen["rows"][0]["event_hold"], "block")
        self.assertNotIn("已入队", frozen["rows"][0]["notification"])
        # A new official release with its own authority has a different version.
        self.now += timedelta(seconds=10)
        release = revision(batch["events"][0], "ok", "resolve", "resolved", "后续解除")
        permit["valid_until"] = (self.now + timedelta(seconds=5)).isoformat()
        ingest_events(self.db, batch | {"events": [release]}, permit, self.now)
        self.selection = (*self.selection[:2], 3)
        new = delivery.preview(self.db, self.selection, APP, USER, self.now)
        self.assertEqual(datetime.fromisoformat(new["end"]), datetime.fromisoformat(permit["valid_until"]))
        self.assertEqual(public_runs(self.db, self.now, False)[0]["refresh_after_ms"], 5000)
        self.send.assert_not_called()

    def test_crash_or_timeout_leaves_no_second_dispatch_or_assumed_delivery(self):
        self.bind()
        self.send.side_effect = InterruptedError("本机模拟退出")
        with self.assertRaises(InterruptedError):
            self.dispatch(self.approve())
        self.assertEqual(self.view()["items"][0]["state"], "派发中")
        with self.assertRaises(ValueError):
            self.approve()
        self.receipt(self.witness())
        self.assertEqual(self.view()["items"][0]["state"], "实收证据已核")
        self.assertEqual(status(self.db, self.now, False)["stages"]["dispatch_to_gateway"]["count"], 0)
        self.send.assert_called_once()

    def test_ambiguous_result_holds_quota_and_witness_cannot_confirm_a_different_version(self):
        self.bind(daily_limit=1)
        self.send.return_value = dict(operation="unknown", code=None, response_digest=None, message_ref=None)
        self.assertEqual(self.dispatch(self.approve()), "状态未知")
        ingest_events(self.db, *event_fixture(self.run_data), self.clock())
        self.selection = (*self.selection[:2], 2)
        with self.assertRaisesRegex(ValueError, "额度"):
            self.approve()
        with self.assertRaises(ValueError):
            self.receipt(self.witness())
        self.assertEqual(self.view()["items"][1]["last_state"], "状态未知")
        self.send.assert_called_once()
