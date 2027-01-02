from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from tests.test_auto_events import Subscription
from tests.test_ths_news import URL, ms
from tianshu import market_news as news, ths_schedule as schedule
from tianshu.auto_events import collect_events


class Observation(TestCase):
    def setUp(self):
        root = TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.db = Path(root.name)/"desk.sqlite"
        self.reader = Subscription()
        self.p = dict(seq="0", tag_id=21103)
        when = ms("2026-07-07T08:06:00")
        self.row = dict(seq="1001", title="测试伊朗传闻", id="100", encoded_url=URL,
                        create_time_ms=when, update_time_ms=when)

    def test_repeated_receipt_preserves_first_knowledge(self):
        now = self.reader.now
        later = now + timedelta(minutes=2)
        for at in (now,later):
            news.archive(self.db, news.map_page("flash-list",self.p,dict(items=[self.row]),at,"a"*64))
        report = news.public_briefs(self.db,later)
        self.assertEqual(len(report["items"]),1)
        self.assertEqual(report["items"][0]["first_seen"],now.isoformat())
        self.assertEqual(report["receipts"][0]["received"],later.isoformat())
        self.assertEqual(news.public_briefs(self.db,now)["receipts"][0]["received"],now.isoformat())

    def test_isolation_and_revision(self):
        now = self.reader.now
        bad = self.row | dict(update_time_ms=self.row["create_time_ms"]-1)
        page = news.map_page("flash-list", self.p, dict(items=[bad, self.row]), now, "a"*64)
        self.assertEqual(page["errors"], {"更新时间早于创建": 1})
        self.assertTrue(news.archive(self.db, page))
        self.assertFalse(news.archive(self.db, page))
        revision = self.row | dict(title="测试更正", update_time_ms=self.row["update_time_ms"]+1)
        later = now.replace(minute=11)
        news.archive(self.db, news.map_page("flash-list", self.p, dict(items=[revision]), later, "b"*64))
        old, = news.public_briefs(self.db, now)["items"]
        self.assertTrue(old["caution"])
        self.assertIsNone(old["published_at"])
        item, = news.public_briefs(self.db, later)["items"]
        self.assertTrue(item["correction"])
        self.assertEqual(item["earlier"][0]["title"], old["title"])

    def test_no_signal_no_implicit_permission(self):
        reader = self.reader
        reader.plan["routes"]["daily"] = dict(url=schedule.ENDPOINTS["daily"])
        reader.plan["financial_api"] = dict(supplements=[dict(kind="flash-list", params=self.p, evidence_ref="test")])
        body = dict(code=0, request_id="test", message="ok", data=dict(items=[self.row]))
        reader._read_route = Mock(return_value=(200, body, reader.now, b"fixture"))
        reader.state["budgets"] = {schedule.HOST: {}}
        collect_events(reader, self.db, 0)
        reader._read_route.assert_not_called()
        reader.plan["events"]["market_observation"] = True
        result = collect_events(reader, self.db, 0)
        self.assertEqual((result["state"], result["accepted"]), ("partial", 0))
        self.assertEqual(len(news.public_briefs(self.db, reader.now)["items"]), 1)
        self.assertNotIn("event_cursor", reader.state)
        reader.now = reader.now.replace(hour=23)
        collect_events(reader, self.db, 0)
        reader._read_route.assert_called_once()
        self.assertFalse(self.db.exists())
