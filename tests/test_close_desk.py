import unittest
from tianshu.review import _closing_facts
from tianshu.market_mood import recap


class CloseDesk(unittest.TestCase):
    def test_touch_not_a_break_without_path(self):
        r = dict(price="9", prior="10", amount="800",
                 bar=dict(high="11", close="9", lower_limit="9", upper_limit="11"))
        facts = dict(session_status="正常")
        _closing_facts(r, facts, None)
        self.assertTrue(facts["at_lower"])
        self.assertEqual(facts["limit_state"], "触板未封")
        self.assertEqual(facts["close_amount"], "800")
        conflict = dict(session_status="冲突")
        _closing_facts(r, conflict, None)
        self.assertNotIn("limit_state", conflict)
        self.assertNotIn("at_lower", conflict)

    def test_prior_high_requires_twenty_and_as_of(self):
        market = dict(day="d2", mood=dict(day="d2", trend=[dict(day="d2")]),
                      rows=[dict(code="000001.SZ")],
                      indexes=[dict(code="000001.SH", name="上证",series=[["d1",10],["d2",11],["d3",99]])])
        r = dict(entity="SZ:stock:000001", points=[dict(time="d1",close=10),dict(time="d2",close=9)])
        recap(market,dict(rows=[r]),{})
        self.assertEqual(market["rows"][0]["recap"], ["相邻收跌"])
        self.assertAlmostEqual(market["mood"]["trend"][0]["indices"][0][1],10)

    def test_sector_time_and_denominators(self):
        from tianshu.market_mood import sector_context
        trace = [[str(i), 100+i] for i in range(21)]
        sector = dict(name="样本", series=trace, returns={"1": 1, "5": 5, "20": 20})
        rows = [dict(code=c, industry="样本", shares=100, wan="1.1", state="有成交记录")
                for c in ("a", "b")]
        market = dict(rows=rows, sectors=[sector], day="20")
        seq = {"a": [("18", 10), ("19", 9), ("20", 11)],
               "b": [("18", 9), ("19", 10), ("21", 999)]}
        sector_context(market, seq, trace)
        sample = sector["sample"]
        self.assertEqual((sample["aligned"], sample["count"], sample["shares"]), (1, 2, 200))
        self.assertEqual(sample["phase"], "扩散")
        self.assertNotIn("net_cny", sample)
        sector_context(market, seq, trace[:10] + trace[11:])
        self.assertNotIn("20", sector["sample"]["relative"])
        self.assertNotIn("phase", sector["sample"])
