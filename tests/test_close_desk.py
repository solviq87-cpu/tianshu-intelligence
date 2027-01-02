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
