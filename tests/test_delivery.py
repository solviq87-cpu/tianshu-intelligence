"""Disposable owner, synthetic daily fixtures, and an in-memory gateway only."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
from threading import Event
from unittest import TestCase
from unittest.mock import patch

from tests.test_events import event_fixture, revision
from tests.test_feishu import APP, SECRET, TOKEN, USER
from tests.test_workbench import AS_OF, fixture
from tianshu import delivery, feishu, notice_cli, owner
from tianshu.archive import backup, save
from tianshu.events import ingest_events
from tianshu.maintenance import status
from tianshu.notice_binding import active_binding, binding_terms, replace_binding, window_terms
from tianshu.outbox import public_outbox
from tianshu.pipeline import analyze, _fingerprint
from tianshu.web import _heads, public_runs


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

    def test_pause_revokes_revision_but_keeps_destination_and_allows_unbind(self):
        from tianshu.notice_binding import set_paused, public_binding
        self.bind()
        safe = public_binding(self.db,self.now)
        self.assertEqual(set(safe), {"state","valid_until","daily_limit"})
        self.assertEqual(safe["state"],"bound")
        from datetime import datetime
        self.assertEqual(public_binding(self.db,datetime.fromisoformat(safe["valid_until"]))["state"],"expired")
        self.assertEqual(public_binding(self.db,self.now),safe)
        old = active_binding(self.db, self.now)
        def toggle(pause):
            rev = active_binding(self.db, self.now, include_paused=True)["revision"]
            code = self.confirm("pause" if pause else "resume", rev)
            set_paused(self.db, rev, pause, code, self.now)
        toggle(True)
        self.assertEqual(public_binding(self.db,self.now)["state"],"paused")
        self.assertIsNone(active_binding(self.db, self.now))
        with self.assertRaises(ValueError):
            self.bind()
        toggle(False)
        new = active_binding(self.db, self.now)
        self.assertNotEqual(old["revision"], new["revision"])
        self.assertEqual(old["channel"], new["channel"])
        toggle(True)
        current = active_binding(self.db, self.now, include_paused=True)
        replace_binding(self.db, None, None, None, self.confirm("unbind", current["revision"]), self.now)
        self.assertIsNone(active_binding(self.db, self.now, include_paused=True))
        self.auth.assert_not_called()
        self.send.assert_not_called()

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

    def test_paired_refresh_tracks_dispatch_and_revocation_without_a_new_quote(self):
        initial = _heads(self.db, self.now)
        self.assertNotIn("notice", initial)
        unbound = Path(self.enterContext(TemporaryDirectory())) / "local.sqlite"
        backup(self.db, unbound)
        self.assertEqual(_heads(unbound, self.now), initial)
        self.assertFalse((unbound.parent / "credentials").exists())
        self.assertFalse((unbound.parent / "runtime").exists())
        self.bind()
        bound_at = self.now
        # A read before the binding must neither disclose nor revoke it.
        self.assertEqual(_heads(self.db, AS_OF), initial)
        binding = active_binding(self.db, self.now)
        updates = []

        def check(expected):
            heads = _heads(self.db, self.now)
            cursor = heads.pop("notice")
            self.assertEqual(heads, initial)
            self.assertRegex(cursor, r"^[a-f0-9]{64}$")
            self.assertNotIn(cursor, (binding["revision"], binding["owner_ref"], binding["approval"]))
            self.assertNotIn(cursor, updates)
            updates.append(cursor)
            self.assertEqual(self.view()["items"][0]["state"], expected)
            self.assertEqual(public_runs(self.db, self.now, False)[0]["rows"][0]["notification"], expected)
            self.assertEqual(_heads(self.db, self.now)["notice"], cursor)

        check("待审核")
        self.auth.side_effect = lambda *args: check("已入队") or TOKEN
        self.send.side_effect = lambda *args: check("派发中") or self.send.return_value
        self.assertEqual(self.dispatch(self.approve()), "网关受理")
        check("网关受理")
        self.receipt(self.witness())
        check("实收证据已核")
        self.assertEqual(_heads(self.db, bound_at), dict(initial, notice=updates[0]))
        replace_binding(self.db, None, None, None, self.confirm("unbind", binding["revision"]), self.now)
        check("实收证据已核")
        self.assertFalse(self.view()["enabled"])
        self.auth.assert_called_once()
        self.send.assert_called_once()

    def test_owner_audit_stops_repeat_after_restoring_a_preclaim_business_copy(self):
        self.bind()
        earlier = self.db.with_name("prior.sqlite")
        backup(self.db, earlier)
        before = _heads(self.db, self.now)
        self.assertEqual(self.dispatch(self.approve()), "网关受理")
        earlier.replace(self.db)  # isolated temporary business file only, same owner vault
        self.assertNotEqual(_heads(self.db, self.now)["notice"], before["notice"])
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


class WindowTests(TestCase):
    """Only in-memory feeds, a fictitious operator and the blocked gateway above."""
    def setUp(self):
        from tests.test_collection import inputs
        from tests.test_review import with_next
        c = self.c = DeliveryTests()
        self.addCleanup(c.doCleanups)
        c.setUp()
        self.plan, self.replies, self.at = inputs("https://example.invalid/")
        data, ref, permit, c.now = with_next()
        permit["valid_until"] = self.plan["valid_until"]
        self.run = analyze(data, ref, c.now, permit)
        c.now -= timedelta(minutes=8)
        self.path = c.db.with_suffix(".window")
        self.spec = dict(automatic_delivery_allowed=True, private_delivery_allowed=True, no_added_cost=True,
                         kinds=["selection"], limit=1, evidence_ref="unit-private-window",
                         valid_until=(self.at + timedelta(minutes=10)).isoformat())
        self.write()
        self.terminal = self.enterContext(patch.object(notice_cli, "_terminal"))
        self.enterContext(patch.object(notice_cli, "_destination", return_value=(APP, USER)))
        self.enterContext(patch.object(notice_cli, "now", side_effect=lambda: c.now))
        self.enterContext(patch.object(notice_cli, "read_secret", side_effect=lambda text:
                                     SECRET if "密钥" in text else c.password))
        self.answer = self.enterContext(patch("builtins.input", return_value="仅授权本批本日零费用自动发给本人"))
        self.output = self.enterContext(patch.object(notice_cli, "print", create=True))
        self.stopped, self.checked = Event(), Event()
        drain = notice_cli._drain

        def monitor(*args):
            try:
                drain(*args)
            finally:
                self.stopped.set()

        def single(*args, **kwargs):
            try:
                return delivery._deliver(*args, **kwargs)
            finally:
                self.checked.set()

        self.enterContext(patch.object(notice_cli, "_drain", monitor))
        self.enterContext(patch.object(notice_cli, "_deliver", single))

    def write(self):
        self.path.write_text(json.dumps(self.spec), encoding="utf-8")
        self.path.chmod(0o600)

    def start(self, active=lambda: True, *, fresh=None):
        self.stopped.clear()
        self.checked.clear()
        self.write()
        return notice_cli.authorize_window(self.c.db, self.path, self.plan, lambda: self.c.now, active, fresh=fresh)

    def archive(self):
        self.c.now = self.at
        save(self.c.db, self.run, self.at)
        self.c.selection = self.run["trade_date"], self.run["rows"][0]["entity_id"], 1

    def events(self):
        from tests.test_auto_events import Subscription
        reader = Subscription()
        self.plan["events"] = reader.plan["events"]
        self.plan["routes"]["events"] = reader.plan["routes"]["events"]
        self.plan["sources"].extend(reader.plan["sources"])
        reader.plan = self.plan
        return reader

    def assert_local(self, create, count):
        reviewed, done = [], Event()

        def check(*args, **kwargs):
            reviewed.append(delivery._deliver(*args, **kwargs))
            if len(reviewed) == count:
                done.set()
            return reviewed[-1]

        with patch.object(notice_cli, "_deliver", check), self.start() as notify:
            create()
            notify()
            self.assertTrue(done.wait(5))
        self.assertEqual(reviewed, [None] * count)
        self.c.auth.assert_not_called()
        self.c.send.assert_not_called()

    def test_foreground_scheduler_to_same_queue_and_receipt_with_one_scope(self):
        from tianshu.scheduler import run
        c, stop = self.c, Event()
        c.now = self.at
        c.bind(topics=["closing"], daily_limit=2)
        self.spec.update(kinds=["selection", "closing"], limit=2)
        self.write()
        requested = []

        def download(url, *_, before_send):
            before_send()
            key = url.path[1:]
            requested.append(key)
            received = c.clock().isoformat()
            if key == "daily":
                data = self.replies[key]["snapshot"]
                data["observations"][0]["received_time"] = data["evidence"][0]["known_at"] = received
            elif key == "reference":
                self.replies[key]["as_of"] = received
                self.replies[key]["benchmark"].update(received_time=received, known_at=received)
            return json.dumps(self.replies[key]).encode()

        def observe(result):
            self.assertEqual(result["close"]["state"], "new")
            self.assertTrue(self.stopped.wait(5))
            stop.set()

        with patch("tianshu.collection._download", download):
            run(c.db, self.plan, notice_auto=self.path, current=lambda: True,
                clock=lambda: c.now, report=observe, stop=stop)
        self.assertEqual(requested, ["context", "daily", "reference"])
        self.answer.assert_called_once()
        self.assertEqual(c.send.call_count, 2)
        self.assertIn("首次入选", c.send.call_args_list[0].args[2])
        self.assertIn("收盘复盘", c.send.call_args_list[1].args[2])
        items = [i for i in c.view()["items"] if i["trade_date"] == self.run["trade_date"]]
        self.assertEqual([i["state"] for i in items], ["网关受理", "网关受理"])
        for item in items:
            times = item["timings"]
            self.assertLess(times["window"], times["queued"])
            self.assertNotIn("receipt", times)
        topic = next(i for i in items if i.get("topic") == "closing")
        c.selection = topic["trade_date"], topic["topic_id"], topic["version"]
        c.receipt(c.witness())
        self.assertEqual(next(i for i in c.view()["items"] if i.get("topic"))["state"], "实收证据已核")
        log = owner.audit(c.db, c.password, c.now)
        self.assertEqual(sum(r["operation"] == "consume_confirmation" and r["action"] == "notice_auto"
                             for r in log), 1)
        self.assertEqual(sum(r["operation"] == "notice_claim" and r["action"] == "notice_auto"
                             for r in log), 2)
        backup(c.db, c.db.with_suffix(".verified"))
        for value in (SECRET, USER, TOKEN, APP, c.password, c.witness(), self.spec["evidence_ref"]):
            self.assertNotIn(value, json.dumps(items) + str(self.output.call_args_list))
            for file in c.db.parent.rglob("*"):
                if file.is_file() and file != self.path:
                    self.assertNotIn(value.encode(), file.read_bytes())

    def test_scope_requires_valid_binding_policy_and_single_use_owner_confirmation(self):
        c = self.c
        with self.assertRaises(ValueError), self.start():
            pass
        c.bind()
        binding = active_binding(c.db, c.now)
        for change in (dict(kinds=[]), dict(kinds=["selection", "selection"]), dict(kinds=["review"]),
                       dict(kinds=["closing"]), dict(kinds=["intraday"]), dict(limit=0), dict(limit=3),
                       dict(limit=True), dict(secret=None), dict(no_added_cost=False),
                       dict(automatic_delivery_allowed=False), dict(private_delivery_allowed=False),
                       dict(evidence_ref=""), dict(valid_until=c.now.isoformat()),
                       dict(valid_until=(self.at + timedelta(days=1)).isoformat())):
            with self.subTest(change=change), self.assertRaises(ValueError):
                window_terms(self.spec | change, binding, self.plan, c.now)
        self.answer.return_value = "仅绑定本人新私聊"
        with self.assertRaises(ValueError), self.start():
            pass
        code = c.confirm("send", "a" * 64)
        with patch.object(notice_cli, "_consent", return_value=code), self.assertRaises(ValueError), self.start():
            pass
        c.auth.assert_not_called()
        c.send.assert_not_called()

    def test_no_implicit_grant_for_backlog_or_unsubscribed_types_and_new_risk_supersedes_selection(self):
        from tests.test_auto_events import wire
        from tianshu.auto_events import collect_events
        c = self.c
        c.bind(topics=["closing"])
        self.archive()
        reader = self.events()
        self.spec.update(kinds=["selection", "closing", "risk"])
        with self.start() as notify:
            c.now += timedelta(seconds=3)
            reader.now = c.now
            reader.items = [wire(event_fixture(self.run)[0]["events"][0])]
            self.assertEqual(collect_events(reader, c.db, 0)["accepted"], 1)
            notify()
            notify()
            self.assertTrue(self.stopped.wait(5))
        c.send.assert_called_once()
        self.assertIn("风险变化", c.send.call_args.args[2])
        current = c.view()["items"]
        self.assertEqual(current[0]["state"], "网关受理")
        self.assertEqual(next(i for i in current if i.get("topic"))["state"], "待审核")
        self.assertEqual(next(i for i in current if i["kind"] == "首次入选")["state"], "已被更新")

    def test_old_quote_cannot_be_reauthorised_by_later_decision_or_summary(self):
        c = self.c
        c.bind(topics=["closing", "plan"], daily_limit=3)
        self.spec.update(kinds=["selection", "closing", "plan"], limit=3)
        c.now = self.at - timedelta(minutes=1)
        self.assertLess(datetime.fromisoformat(self.run["rows"][0]["received_time"]), c.now)
        self.assert_local(self.archive, 3)
        self.assertEqual([i["state"] for i in c.view()["items"] if i["trade_date"] == self.run["trade_date"]],
                         ["待审核"] * 3)

    def test_a_later_price_cannot_extend_the_earlier_independent_receipt(self):
        from tests.test_review import with_next
        self.c.bind()
        self.c.now = self.at - timedelta(minutes=1)
        data, ref, permit, _ = with_next()
        permit["valid_until"] = self.plan["valid_until"]
        data["observations"][0]["received_time"] = self.at.isoformat()
        ref["benchmark"]["received_time"] = (self.at - timedelta(minutes=2)).isoformat()
        self.run = analyze(data, ref, self.at, permit)
        self.assert_local(self.archive, 1)

    def test_previously_received_news_still_blocks_locally_without_automatic_forwarding(self):
        c = self.c
        c.bind(topics=["official"])
        self.archive()
        self.events()
        batch, permit = event_fixture(self.run)
        route = self.plan["routes"]["events"]
        permit.update(evidence_ref=self.plan["evidence_ref"], valid_until=self.plan["valid_until"],
                      sources=[route["source"], route["upstream"]])
        batch["events"].append(dict(batch["events"][0], impact="catalyst", event_id="other",
                                    title="另一个合成公告", url="https://issuer.example.invalid/notices/02",
                                    evidence_ref="unit-other-notice"))
        self.spec.update(kinds=["risk", "official"], limit=2)
        c.now += timedelta(seconds=10)

        def import_late():
            c.now += timedelta(seconds=3)
            self.assertEqual(ingest_events(c.db, batch, permit, c.now), 2)

        self.assert_local(import_late, 2)
        row, = public_runs(c.db, c.now, False, focus="latest")[0]["rows"]
        self.assertEqual((row["status"], row["event_hold"]), ("blocked", "block"))

    def test_silence_cannot_start_transport(self):
        c = self.c
        c.bind(quiet_hours=[["15:00", "08:00"]])
        with self.start() as notify:
            self.archive()
            notify()
            self.assertTrue(self.checked.wait(5))
        c.auth.assert_not_called()
        c.send.assert_not_called()
        self.assertEqual(c.view()["items"][0]["state"], "待审核")

    def during_vault_read(self, stage, change):
        """Interleave one change after the review has released its write lock."""
        review, policy = delivery._review, delivery.private_policy
        waiting, changed = Event(), Event()

        def checked(*args, **kwargs):
            result = review(*args, **kwargs)
            if kwargs.get(stage):
                waiting.set()
            return result

        def delayed(*args):
            result = policy(*args)
            if waiting.is_set():
                waiting.clear()
                change()
                changed.set()
            return result

        with (patch.object(delivery, "_review", checked), patch.object(delivery, "private_policy", delayed),
              self.start() as notify):
            self.archive()
            self.c.now += timedelta(seconds=59, milliseconds=999)
            notify()
            self.assertTrue(self.stopped.wait(5))
        self.assertTrue(changed.is_set())
        self.c.send.assert_not_called()

    def test_silence_starts_during_pre_authentication_check(self):
        c = self.c
        c.bind(quiet_hours=[["15:09", "15:10"]])
        self.during_vault_read("fresh", lambda: setattr(c, "now", self.at + timedelta(minutes=1)))
        c.auth.assert_not_called()
        self.assertNotIn("reserved", c.view()["items"][0]["timings"])

    def test_silence_starts_during_post_claim_check(self):
        c = self.c
        c.bind(quiet_hours=[["17:00", "18:00"], ["15:09", "08:00"]])
        self.during_vault_read("claimed", lambda: setattr(c, "now", c.now + timedelta(milliseconds=2)))
        c.auth.assert_called_once()
        item = c.view()["items"][0]
        self.assertIn("reserved", item["timings"])
        self.assertNotIn("started", item["timings"])

    def test_new_risk_during_post_claim_check_stays_local_and_prevents_dispatch(self):
        c = self.c
        c.bind()
        self.during_vault_read("claimed", lambda: ingest_events(c.db, *event_fixture(self.run), c.now))
        c.auth.assert_called_once()
        risk, old = c.view()["items"][:2]
        self.assertEqual((risk["kind"], risk["state"], old["state"]), ("风险变化", "待审核", "已被更新"))
        self.assertIn("reserved", old["timings"])
        self.assertNotIn("started", old["timings"])

    def test_different_collector_permit_does_not_inherit_automatic_consent(self):
        c = self.c
        c.bind()
        self.plan["evidence_ref"] = "different-private-scope"
        with self.start() as notify:
            self.archive()
            notify()
            self.assertTrue(self.checked.wait(5))
        c.auth.assert_not_called()
        c.send.assert_not_called()

    def test_manual_claim_consumes_shared_quota_and_stops_scope(self):
        c = self.c
        c.bind(topics=["closing"], daily_limit=1)
        self.spec.update(kinds=["closing"])
        with self.start() as notify:
            self.archive()
            self.assertEqual(c.dispatch(c.approve()), "网关受理")
            notify()
            self.assertTrue(self.stopped.wait(5))
        c.auth.assert_called_once()
        c.send.assert_called_once()
        self.assertEqual(next(i for i in c.view()["items"] if i.get("topic"))["state"], "待审核")

    def test_announcement_due_during_authentication_stops_before_claim(self):
        c = self.c
        c.bind()
        with self.start(fresh=lambda: not c.auth.called) as notify:
            self.archive()
            notify()
            self.assertTrue(self.stopped.wait(5))
        c.auth.assert_called_once()
        c.send.assert_not_called()
        self.assertNotIn("reserved", c.view()["items"][0]["timings"])

    def test_loss_of_scope_after_authentication_or_after_claim_never_sends(self):
        c = self.c
        c.bind()
        before = delivery.append_step

        def change(*args):
            before(*args)
            if args[2] == "reserved":
                # Even restoring precisely the previous bytes cannot renew this window.
                replacement = self.path.with_suffix(".changed")
                replacement.write_bytes(self.path.read_bytes())
                replacement.chmod(0o600)
                replacement.replace(self.path)

        with patch.object(delivery, "append_step", change), self.start() as notify:
            self.archive()
            notify()
            self.assertTrue(self.stopped.wait(5))
        c.auth.assert_called_once()
        c.send.assert_not_called()
        self.assertEqual(c.view()["items"][0]["state"], "派发中")
        with self.assertRaises(ValueError):
            c.approve()

    def test_unbind_during_identity_check_is_final(self):
        c = self.c
        c.bind()

        def revoke(*_):
            key = active_binding(c.db, c.now)["revision"]
            replace_binding(c.db, None, None, None, c.confirm("unbind", key), c.now)
            c.bind()
            return TOKEN

        c.auth.side_effect = revoke
        with self.start() as notify:
            self.archive()
            notify()
            self.assertTrue(self.stopped.wait(5))
        c.auth.assert_called_once()
        c.send.assert_not_called()

    def test_scope_stops_on_expiry_clock_rollback_profile_change_and_terminal_loss(self):
        c = self.c
        c.bind()
        active = True
        for reason in ("expired", "rollback", "changed", "detached"):
            with self.subTest(reason=reason):
                c.now = self.at
                active = True
                with self.start(lambda: active) as notify:
                    if reason == "expired":
                        c.now = datetime.fromisoformat(self.spec["valid_until"])
                    elif reason == "rollback":
                        c.now -= timedelta(seconds=1)
                    elif reason == "changed":
                        active = False
                    else:
                        self.terminal.side_effect = ValueError("终端断开")
                    notify()
                    self.assertTrue(self.stopped.wait(5))
        c.auth.assert_not_called()
        c.send.assert_not_called()

    def test_unknown_result_halts_remaining_work_without_claiming_receipt(self):
        c = self.c
        c.bind(topics=["closing"])
        self.spec.update(kinds=["selection", "closing"], limit=2)
        c.send.return_value = dict(operation="unknown", code=None, response_digest=None, message_ref=None)
        with self.start() as notify:
            self.archive()
            notify()
            self.assertTrue(self.stopped.wait(5))
            notify()
        c.send.assert_called_once()
        self.assertEqual({i["state"] for i in c.view()["items"] if i["trade_date"] == self.run["trade_date"]},
                         {"状态未知", "待审核"})
        with self.assertRaises(ValueError):
            c.approve()
