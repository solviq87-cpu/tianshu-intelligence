from datetime import datetime, timedelta
from unittest import TestCase

from tools.verify_daily import CHINA
from tianshu.boll_history import observe, path, summarize
from tianshu.boll_study import sign_diagnostic


class LocalReplay(TestCase):
    def test_unconfirmed_tail_cannot_reenter(self):
        now = datetime(2026,12,31,tzinfo=CHINA)
        items = []
        for i in range(62):
            day = now-timedelta(days=63-i)
            if day.weekday()<5:
                items.append(dict(trade_date=str(day.date()),entity_id="test",high_cny=11,
                                  close_cny_unadjusted=10,low_cny=9,volume_shares=10))
        items[-2].update(ready_time="unknown",source_time=None)
        row = observe((items,"ths",now))
        self.assertEqual((row["bars"],row["cut"]),(len(items)-2,2))

    def test_disjoint_cash_fee_and_drawdown(self):
        daily = {i:[[r],[],[],[],[0],[0]] for i,r in enumerate([-10,90,90,-10,90,90,90])}
        p = path(list(range(8)),2,daily,0)
        self.assertEqual(p["positions"],2)
        self.assertAlmostEqual(p["paths"][0]["max_drawdown_pct"],19)
        self.assertAlmostEqual(p["paths"][1]["compounded_pct"],100*(.899**2-1))
        self.assertIsNone(path(list(range(8)),2,daily,1)["paths"])
        self.assertEqual(sign_diagnostic([(1,0)]*6,64)["adjusted_sign_p"],1.)

    def test_common_support_boundary_gap_and_duplicate(self):
        days = list(range(80))
        def row(key,end):
            return dict(entity=key,first=0,ready=[1]*4,hits=[1]*4,bars=end,cut=0,
                samples=[[i,10 if i<70 else 20,[True]*6] for i in days[60:end]])
        a,b = row("a",80),row("b",79)
        a["samples"][0][2][3] = None
        src = dict(source="ths",requested=2,rows=[a,b])
        out = summarize(src,days)
        self.assertEqual(out["common"],38)
        p,q = out["stats"][0]["periods"][:2]
        self.assertEqual(p["mean"],0)
        self.assertEqual(q["missing"],1)
        self.assertIsNone(q["path"])
        b["entity"]="a"
        with self.assertRaises(ValueError):
            summarize(src,days)
