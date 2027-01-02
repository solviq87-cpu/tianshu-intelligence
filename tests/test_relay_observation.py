from unittest import TestCase
from tianshu.relay_observation import technical, lessons, screen, FIRST, SECOND


class RelayObservation(TestCase):
    def test_yang_and_break_failure(self):
        bars = [(10,100,11,9,8)]*20+[(9.8,200,11.5,9.5,9)]
        t = technical(bars)
        self.assertTrue(t["yang"] and t["touch"])
        self.assertFalse(t["prev_up"] or t["breakout"])
        rows = {}
        lessons(bars,rows,len(bars))
        self.assertEqual(rows["放量触前高未站稳"]["pending"],1)
        self.assertEqual(rows["阳线但低于相邻收盘"]["up"],0)
        bars.append((7,300,9,9,7))
        self.assertTrue(technical(bars)["breakdown"])

    def test_both_lanes_max_three_and_risk_veto(self):
        codes = ["60000%d.SH"%n for n in range(6)]
        names = {c:dict(name=c,st=c==codes[0],roster_status="正常交易",close="12",
                   limit_observation=dict(reported=1 if i<2 else 2,tags=[]),
                   extra=dict(total_cap_cny="5000000000",turnover_pct="9")) for i,c in enumerate(codes)}
        up = {c:dict(name=c,price_cny="12",streak=1 if i<2 else 2,is_new=False,is_st=False,
                     seal_amount_cny=100-i,max_seal_amount_cny=100) for i,c in enumerate(codes)}
        roles = {c:[dict(name="甲",role="中军",count=3)] for c in codes}
        quotes = {c:(0,[(10,10,10,10,10)]*20+[(12,30,12,11,11)]) for c in codes}
        def run(second):
            return screen({},dict(day="d",topics=dict(high=2)),{FIRST:codes[:2],SECOND:second},
                          names,up,quotes,roles,{"甲":dict(days=1)},"time")["items"]
        rows = run(codes[2:])
        self.assertEqual([r["code"] for r in rows if r.get("verify")],codes[1:4])
        self.assertTrue(rows[-1]["excluded"])
        with self.assertRaises(ValueError):
            run(codes)
