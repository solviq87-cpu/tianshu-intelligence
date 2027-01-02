from datetime import timedelta
from unittest import TestCase

from tests.test_ths_signals import AT, STOCK, UP, POOL, page, read
from tianshu.history_topics import map_receipt, relay_follow


class BoardReceipts(TestCase):
    def test_null_opens_not_zero_and_missing_code_isolated(self):
        payload = page(UP|dict(limit_up_reason="合成原因",open_times=None),UP|dict(thscode=None))
        when = AT+timedelta(days=1)
        rec = dict(kind="limit-up-pool",args=POOL,data=payload,started=when.isoformat(),
                   at=when.isoformat(),status=200,code=0,digest="a"*64)
        got = map_receipt(rec,when)
        self.assertEqual(got["rejected"],{"证券代码缺失":1})
        self.assertNotIn("reported_opens",got["rows"][STOCK["thscode"]])
        self.assertEqual(got["rows"][STOCK["thscode"]]["vendor_reason"],"合成原因")
        with self.assertRaises(ValueError):
            map_receipt(rec|dict(at=AT.isoformat()),when)
        opening = STOCK|dict(last_price=10, price_change_ratio_pct=0,turnover_ratio_pct=4,
                             turnover=20,open_times=None,first_seal_time="10:10",last_seal_time="10:11")
        x,=read("limit-break-pool",POOL,page(opening))["items"]
        self.assertNotIn("breaks",x)
        with self.assertRaises(ValueError):
            read("limit-break-pool",POOL,page(opening|dict(last_seal_time="10:09")))

    def test_first_day_cannot_use_last_day_as_previous(self):
        from tianshu.history_topics import transitions
        from collections import defaultdict
        page = {"rows":{"A":{"name":"甲"}}}
        book = {"first":{"limit-up-pool":page},"last":{"limit-break-pool":page}}
        groups = defaultdict(list)
        transitions(book,["first","last"],0,groups)
        self.assertFalse(groups)
        transitions(book,["first","last"],1,groups)
        self.assertEqual(groups["昨涨停，今开板未封"],["A"])

    def test_loss_kept_missing_not_zero_latest_excluded(self):
        dates=["1","2","3"]
        s=[dict(day=d,phase="升温") for d in dates]
        x=dict(name="测试",price_cny=10,streak=2)
        book={d:{"limit-up-pool":dict(rows={"a":x,"b":x})} for d in ("1","3")}
        r,=relay_follow(s,book,{"a":(0,[(10,),(9,),(10,)])},dates,{"a":x})
        self.assertEqual((r["aligned"],r["total"],r["positive"],r["windows"]),(1,2,0,1))
        self.assertAlmostEqual(r["worst"],-10)

    def test_theme_tie_missing_amount_and_multiple_labels(self):
        from tianshu.history_topics import themes
        from tianshu.history_local import _RECORD
        up = {k:dict(vendor_reason="甲+乙+乙", name=k, streak=1,price_cny=10) for k in ("a","b","c")}
        quotes = {k:(0,[(10,)]) for k in up}
        def compute(amounts,old=None):
            windows = {k:(_RECORD.pack(20261231,1000,1000,1000,1000,v,10,0),) for k,v in amounts.items()}
            return themes(up,{},up,windows,quotes,"2026-12-31",0,old or {},False)
        a, roles = compute(dict(a=50,b=40,c=30))
        self.assertEqual(len(roles["a"]),2)
        self.assertEqual((a["甲"]["leader"],a["甲"]["center"]),("a","b"))
        b,_ = compute(dict(a=40,b=50,c=30),a)
        self.assertEqual(b["甲"]["changed"],"a")
        tie,_ = compute(dict(a=50,b=50,c=30))
        self.assertIsNone(tie["甲"]["leader"])
        self.assertFalse(compute(dict(a=50,b=40))[1])

    def test_sample_path_not_worst_window(self):
        from tianshu.market_cycle import window_metrics
        a = window_metrics([20, -10, 0, -10])
        self.assertAlmostEqual(a["sample_drawdown"],19)
        self.assertEqual((a["positive_pct"],a["ratio"],a["worst"]),(25,2,-10))
        self.assertIsNone(window_metrics([])["sample_drawdown"])
        self.assertIsNone(window_metrics([0,3])["ratio"])
        self.assertEqual(window_metrics([0])["positive_pct"],0)
