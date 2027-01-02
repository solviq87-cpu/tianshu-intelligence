from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase

from tools.verify_daily import CHINA
from tianshu.relay_journal import sync,detail


class Replay(TestCase):
    def test_restart_and_no_future(self):
        at=datetime(2026,12,31,16,tzinfo=CHINA)
        days=["2026-12-29","2026-12-30","2026-12-31"]
        pages={d:{"limit-up-pool":dict(digest=d,received=at.isoformat(),rejected={},
                  rows={"X":dict(name="甲",price_cny=10,streak=1)} if i==0 else {})} for i,d in enumerate(days)}
        with TemporaryDirectory() as root:
            path=Path(root)/"private"
            for n in range(1,4):
                data=SimpleNamespace(topics=({d:pages[d] for d in days[:n]}, {},
                     {"X":(0,[(10,5,10,9,8),(9,4,12,10,9),(12,6,12,11,11)][:n])},days[:n],{}))
                market=dict(day=days[n-1],rows=[dict(code="X",name="甲")])
                before=sync(path,market,data,at)
                inode=path.stat().st_ino
                self.assertEqual(before,sync(path,market,data,at))
                self.assertEqual(path.stat().st_ino,inode)
                self.assertEqual(before[-1]["counts"]["1"]["down"],int(n>1))
            row=detail(path,days[0],"",0,days[-1])["rows"][0]
            self.assertIsNone(row["continued"])
            self.assertEqual(row["results"]["1"]["move"],-10)
            self.assertEqual(detail(path,days[0],"",0,days[0])["rows"][0]["results"],{})
            data.topics[2]["X"][1][1]=(11,4,12,10,9)
            with self.assertRaises(ValueError):
                sync(path,market,data,at)
            self.assertEqual(path.stat().st_ino,inode)

    def test_old_flags_are_not_proof(self):
        from tianshu.relay_journal import verified
        for flag in (True, False):
            row = dict(continuation=flag, results={"1":{"day":"2026-12-30"}})
            self.assertIsNone(verified(row,"2026-12-31"))
            row["promotion"]=dict(version="eligible-limit-v1",day="2026-12-30",source="page",promoted=flag)
            self.assertIsNone(verified(row,"2026-12-29"))
            self.assertIsNone(verified(row,"2026-12-30"))
            row.update(price="10",applicable_prior=dict(day="2026-12-29",checked=True,source="a",value="10"))
            self.assertIsNone(verified(row,"2026-12-30"))
            row["applicable_prior"]["day"]="2026-12-30"
            self.assertIs(verified(row,"2026-12-30"),flag)
