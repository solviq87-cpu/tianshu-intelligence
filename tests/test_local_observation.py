from datetime import datetime
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tianshu.collection import Reader, CHINA, validate
from tianshu.local_observation import cycle, health


def profile():
    plan=dict(observation_only=True,automated_collection=True,local_analysis_and_archive=True,no_added_cost=True,
 evidence_ref="仅测试",
 batch_id="personal-local-observation",valid_from="2027-01-02T00:00:00+08:00",valid_until="2028-01-01T00:00:00+08:00",
 sources=["tdx-tq","tdx","AShareAPI","ashareapi"],timeout_ms=3000,max_bytes=1048576,retry_seconds=60,
 routes=dict(primary=dict(url="http://127.0.0.1:17709/",source="tdx-tq",upstream="tdx",format="tdx-tq-pricevol",version="TQ模块版本未回报",valid_seconds=15,daily_limit=1000,min_interval_ms=15000),
 breadth_hint=dict(format="ashareapi-changedist",url="https://api.ashareapi.com/v1/changedist",source="AShareAPI",upstream="ashareapi",daily_limit=12,min_interval_ms=31000)))
    return plan


class ObservationTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name)/"test.db"
        self.plan = profile()
        config = self.db.parent/"collection.json"
        config.write_text(json.dumps(self.plan))
        config.chmod(0o600)
        for target, value in (("tianshu.local_observation.scope", ["SZ:stock:000001"]),
                              ("tianshu.collection._download", b"{}")):
            obj = patch(target, return_value=value)
            self.fetch = obj.start()
            self.addCleanup(obj.stop)

    def tick(self, day, hour, minute, second=0):
        now = datetime(2027,1,day,hour,minute,second,tzinfo=CHINA)
        return cycle(self.db, Reader(self.db,self.plan,lambda:now))["observation"]["state"]

    def test_owner_approval_once_and_no_issuer_on_wrong_password(self):
        from types import SimpleNamespace
        from tianshu import owner,scheduler
        from tianshu.local_observation import planned_open
        import secrets
        now=datetime(2027,1,3,9,tzinfo=CHINA)
        self.assertEqual(planned_open(self.plan,now)["scope"],"2027-01-04T09:10:00+08:00")
        password=secrets.token_urlsafe(24)
        owner.initialize(self.db,password,now)
        args=SimpleNamespace(db=self.db,profile=self.db.parent/"collection.json",
                             stop=False,background=True,once=False,required_bytes=None)
        grants=[]
        with patch("tianshu.owner_cli.now",return_value=now), patch("tianshu.background.launch") as launch:
            def copy(issued,grant):
                grants.append(issued)
                owner.pair(self.db,grant,now,trusted=True,scope="desktop-v1")
            with patch("tianshu.owner_cli.read_secret",return_value="invalid"), self.assertRaises(ValueError):
                scheduler.execute(args,desktop_copy=copy)
            launch.assert_not_called()
            self.assertFalse(grants)
            with patch("tianshu.owner_cli.read_secret",return_value=password) as prompt:
                scheduler.execute(args,desktop_copy=copy)
                prompt.assert_called_once()
            launch.assert_called_once()
            self.assertEqual(grants,[now])

    def test_worker_reports_real_wake_and_stops_on_closed_day(self):
        from threading import Event
        from tianshu.background import schedule_status
        from tianshu.scheduler import run
        stop = Event()
        reports = []
        def wait(seconds):
            reports.append((seconds,schedule_status(self.db)))
            stop.set()
        stop.wait = wait
        run(self.db,self.plan,clock=lambda:datetime(2027,1,2,20,tzinfo=CHINA),stop=stop)
        seconds, report = reports[0]
        self.assertEqual(seconds,14400)
        self.assertEqual(report["state"],"running")
        self.assertEqual(report["jobs"]["observation"]["state"],"closed")
        self.assertEqual(schedule_status(self.db)["state"],"stopped")
        self.fetch.assert_not_called()

    def test_closed_and_lunch(self):
        self.assertEqual(self.tick(2,10,0),"closed")
        self.assertEqual(self.tick(4,12,0),"waiting")
        self.tick(4,15,0)
        self.fetch.assert_not_called()

    def test_restart_and_rollover(self):
        self.fetch.return_value = json.dumps(dict(id=1,result=dict(Value={
            "000001.SZ":dict(Now=10,LastClose=10,Volume=2)}))).encode()
        self.assertEqual(self.tick(4,9,25),"observed")
        self.tick(4,9,26)
        self.assertEqual(self.fetch.call_count,1)
        self.fetch.side_effect = TimeoutError()
        self.tick(4,9,30)
        result = health(self.db)
        self.assertEqual(result["primary"]["count"],1)
        self.assertEqual(result["primary"]["status"],"超时")
        self.assertEqual(result["breadth_hint"]["used"],1)
        self.tick(5,9,25)
        self.assertEqual(health(self.db)["primary"]["used"],1)
        self.assertTrue(list((self.db.parent/"runtime").glob("*.collection.2027-01-04")))

    def test_invalid_fields_and_no_signal_upgrade(self):
        self.tick(4,10,10)
        self.assertIsNone(health(self.db)["primary"]["received"])
        with self.assertRaises(ValueError):
            validate(dict(self.plan, intraday={}))
        with self.assertRaises(ValueError):
            validate(dict(self.plan,observation_only=False))
