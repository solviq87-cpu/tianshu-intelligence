"""Owner opt-in on disposable fixtures only, with all external access blocked."""

from datetime import datetime, timedelta, timezone
import json
from unittest import TestCase
from unittest.mock import patch

from tests import test_delivery as single
from tests.test_events import event_fixture, revision
from tests.test_review import with_next
from tests.test_study import study_fixture
from tianshu import delivery
from tianshu.archive import backup, list_runs, save
from tianshu.events import ingest_events
from tianshu.notice_binding import active_binding, replace_binding
from tianshu.pipeline import analyze
from tianshu.study import save_study


def options(case, *topics, blocked=False, limit=3):
    data, ref, permit, now = with_next()
    case.now = now
    if blocked:
        data["evidence"][0]["amount"] -= 1
    case.bind(topics=list(topics), daily_limit=limit)
    run = analyze(data, ref, now, permit)
    save(case.db, run, now)
    return run


def select(case, topic):
    item = next(x for x in case.view()["items"] if x.get("topic") == topic)
    case.selection = item["trade_date"], item["topic_id"], item["version"]
    return item


def preview(case):
    return delivery.preview(case.db, case.selection, single.APP, single.USER, case.now)["text"]


class PreferenceTests(TestCase):
    def setUp(self):
        # Same disposable identity and blocked network as the single-event path.
        self.c = single.DeliveryTests()
        self.addCleanup(self.c.doCleanups)
        self.c.setUp()

    def test_deadline_of_daily_permission_applies_to_all_versions_and_in_flight_approval(self):
        c = self.c
        data, ref, permit, c.now = with_next()
        c.bind(topics=["closing", "plan"])
        until = c.now + timedelta(seconds=1)
        permit["valid_until"] = until.astimezone(timezone.utc).isoformat()
        run = analyze(data, ref, c.now, permit)
        self.assertEqual(run["expires_at"], permit["valid_until"])
        self.assertEqual(json.loads(run["frozen_inputs"])[1]["expires_at"], data["expires_at"])
        with self.assertRaisesRegex(ValueError, "许可期限"):
            save(c.db, run | {"expires_at": data["expires_at"]}, c.now)
        with self.assertRaisesRegex(ValueError, "授权已到期"):
            save(c.db, run, until)
        save(c.db, run, c.now)
        view = single.public_runs(c.db, c.now, False, focus="latest")[0]
        self.assertEqual(view["refresh_after_ms"], 1000)
        self.assertNotIn("authorization_until", view)
        self.assertEqual(select(c, "closing")["state"], "待审核")
        self.assertEqual(select(c, "plan")["state"], "待审核")
        approval = c.approve()
        c.now = until - timedelta(milliseconds=100)
        with self.assertRaisesRegex(ValueError, "过期"):
            c.dispatch(approval)
        c.auth.assert_not_called()
        c.send.assert_not_called()
        for at in (until - timedelta(microseconds=1), until):
            c.now = at
            jobs = [r for r in c.view()["items"] if r["trade_date"] == run["trade_date"]]
            self.assertEqual(len(jobs), 3)
            self.assertTrue(all(r["state"] == "已过期" and datetime.fromisoformat(r["expires_at"]) == until
                                for r in jobs))
            original = single.public_runs(c.db, at, False, focus="latest")[0]
            self.assertTrue(original["expired"])
            self.assertNotIn("refresh_after_ms", original)
            self.assertEqual(original["rows"][0]["status"], "eligible")

    def test_previous_records_without_daily_permission_end_are_not_dispatchable(self):
        c = self.c
        data, ref, permit, c.now = with_next()
        c.bind(topics=["closing"])
        run = analyze(data, ref, c.now, permit)
        self.assertEqual(run["expires_at"], data["expires_at"])
        del run["authorization_until"]
        save(c.db, run, c.now)
        rows = [r for r in c.view()["items"] if r["trade_date"] == run["trade_date"]]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["state"], "许可期限待核")
        archived = single.public_runs(c.db, c.now, False, focus="latest")[0]
        self.assertTrue(archived["expired"])
        self.assertEqual(archived["rows"][0]["notification"], "许可期限待核")
        c.selection = run["trade_date"], run["rows"][0]["entity_id"], 1
        with self.assertRaisesRegex(ValueError, "许可期限"):
            c.approve()
        c.auth.assert_not_called()
        c.send.assert_not_called()

    def test_zero_selections_without_inventing_eligibility_or_sending(self):
        c = self.c
        run = options(c, "closing", "plan", blocked=True)
        self.assertEqual(run["rows"][0]["status"], "blocked")
        save(c.db, run, c.clock())
        self.assertEqual([x["kind"] for x in c.view()["items"] if x["trade_date"] == run["trade_date"]],
                         ["收盘复盘"])
        self.assertEqual(select(c, "closing")["state"], "待审核")
        body = preview(c)
        self.assertIn("入选 0 只", body)
        self.assertIn("风险拦截 1 只", body)
        for forbidden in ("private", single.USER, "990099", "测试股"):
            self.assertNotIn(forbidden, body)
        c.auth.assert_not_called()
        c.send.assert_not_called()

    def test_daily_summary_shares_single_claim_receipt_quota_and_recovery(self):
        c = self.c
        run = options(c, "closing", "plan", limit=1)
        select(c, "plan")
        self.assertIn("2026-10-08", preview(c))
        before = c.db.with_suffix(".before")
        backup(c.db, before)
        self.assertEqual(c.dispatch(c.approve()), "网关受理")
        c.receipt(c.witness())
        self.assertEqual(select(c, "plan")["state"], "实收证据已核")
        select(c, "closing")
        with self.assertRaisesRegex(ValueError, "额度"):
            c.approve()
        c.selection = run["trade_date"], run["rows"][0]["entity_id"], 1
        with self.assertRaisesRegex(ValueError, "额度"):
            c.approve()
        restored = c.db.with_suffix(".verified")
        backup(c.db, restored)
        before.replace(c.db)
        self.assertIn("已占用", select(c, "plan")["state"])
        with self.assertRaisesRegex(ValueError, "占用"):
            c.approve()
        c.send.assert_called_once()

    def test_risk_after_approval_blocks_plan_and_deduplicates_the_official_source(self):
        c = self.c
        run = options(c, "plan", "official")
        select(c, "plan")
        consent = c.approve()
        batch, permit = event_fixture(run)
        c.now += timedelta(seconds=8)
        ingest_events(c.db, batch, permit, c.now)
        with self.assertRaises(ValueError):
            c.dispatch(consent)
        self.assertEqual(select(c, "plan")["state"], "已被更新")
        types = [x["kind"] for x in c.view()["items"]]
        self.assertIn("风险变化", types)
        self.assertNotIn("官方重要公告", types)
        fixed = revision(batch["events"][0], "ok", "resolve", "resolved", "更正后解除")
        ingest_events(c.db, batch | dict(events=[fixed]), permit, c.clock())
        with self.assertRaises(ValueError):
            c.approve()
        c.auth.assert_not_called()
        c.send.assert_not_called()

    def test_important_official_only_corrections_and_revocation(self):
        c = self.c
        c.bind(topics=["official"])
        batch, permit = event_fixture(c.run_data)
        original, = batch["events"]
        permit["valid_until"] = (c.now + timedelta(seconds=12)).isoformat()
        original["impact"] = "catalyst"
        ingest_events(c.db, batch, permit, c.now)
        first = select(c, "official")
        self.assertEqual(c.view()["refresh_after_ms"], 12000)
        text = preview(c)
        self.assertIn("官方原文发布", text)
        self.assertNotIn(original["title"], text)
        self.assertNotIn(original["url"], text)
        self.assertEqual(ingest_events(c.db, batch, permit, c.clock()), 0)
        correction = revision(original, "fix", "correct", "catalyst", "更正")
        c.now += timedelta(seconds=5)
        ingest_events(c.db, batch | dict(events=[correction]), permit, c.now)
        with self.assertRaises(ValueError):
            c.approve()
        changed = select(c, "official")
        self.assertEqual((changed["topic_id"], changed["version"]), (first["topic_id"], 2))
        self.assertIn("官方原文更正", preview(c))
        revision_id = active_binding(c.db, c.now)["revision"]
        replace_binding(c.db, None, None, None, c.confirm("unbind", revision_id), c.clock())
        c.bind(topics=["official"])
        self.assertEqual(select(c, "official")["state"], "订阅失效")
        self.assertEqual(c.view()["refresh_after_ms"], 3600000)
        with self.assertRaises(ValueError):
            c.approve()
        c.send.assert_not_called()

    def test_learning_only_daily_maturity_progress_and_not_simulated_returns(self):
        c = self.c
        batches, spec, grant = study_fixture()
        c.db = c.db.with_name("learning.sqlite")
        c.now = datetime.fromisoformat(batches[0][1]["as_of"])
        single.owner.initialize(c.db, c.password, c.now)
        for i, (data, ref, permit) in enumerate(batches):
            data["mode"] = permit["mode"] = "daily"
            c.now = datetime.fromisoformat(ref["as_of"])
            if i == len(batches) - 1:
                c.bind(topics=["learning"])
            save(c.db, analyze(data, ref, c.now, permit), c.now)
        spec["mode"] = grant["mode"] = "daily"
        key, _, counts = save_study(c.db, spec, grant, c.clock())
        self.assertGreater(counts["mature"], 0)
        self.assertFalse(save_study(c.db, spec, grant, c.clock())[1])
        item = select(c, "learning")
        self.assertEqual((item["report_id"], item["version"]), (key, 1))
        body = preview(c)
        self.assertIn("已成熟", body)
        self.assertNotIn("收益", body)
        self.assertNotIn("模拟", body)
        self.assertNotIn("990099", body)
        c.send.assert_not_called()

    def test_preference_default_subscription_boundary_and_atomic_failure(self):
        c = self.c
        for invalid in (["plan", "plan"], ["all"], "plan", None, [False]):
            with self.assertRaises(ValueError):
                c.bind(topics=invalid)
        c.bind()
        docs, grant = event_fixture(c.run_data)
        docs["events"][0]["impact"] = "catalyst"
        ingest_events(c.db, docs, grant, c.now)
        self.assertFalse(any("topic_id" in row for row in c.view()["items"]))
        with patch("tianshu.notice_topics._enable", side_effect=ValueError("模拟事务失败")):
            with self.assertRaisesRegex(ValueError, "模拟事务失败"):
                options(c, "closing")
        self.assertEqual(len(list_runs(c.db, c.now)), 1)
        c.send.assert_not_called()
