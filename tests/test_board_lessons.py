from unittest import TestCase
from tianshu.board_lessons import compare


class BoardEvidence(TestCase):
    def study(self, bars, broken=False):
        days = list(range(len(bars)))
        item = dict(name="甲",price_cny="10",streak=1)
        book = {3:{"limit-up-pool":{"rows":{"A":item}}}}
        if broken:
            book[4] = {"limit-break-pool":{"rows":{"A":dict(name="甲",price_cny="9")}}}
        return compare(book, {"A":(0,bars)}, days, {"A":{"name":"甲"}}, {})["groups"]

    def test_no_label_before_maturity(self):
        bars = [(10,10,10,9,8)]*4+[(9,7,10,10,9),(11,14,12,10,9)]
        first = self.study(bars)
        self.assertEqual(first["首板回踩守低点"]["pending"],1)
        self.assertEqual(first["首板回踩守原收"]["lost"],1)
        self.assertEqual(first["断板后量价反包"]["pending"],0)
        final = self.study(bars+[(10,10,11,11,10)], True)
        self.assertEqual(final["断板后量价反包"]["down"],1)
        self.assertEqual(final["首板回踩守低点"]["down"],1)

    def test_high_without_close_is_not_confirmation(self):
        bars = [(10,10,10,9,8)]*4+[(9,7,10,10,9),(10,14,12,10,9)]
        self.assertEqual(self.study(bars,True)["断板后量价反包"]["failed_attempts"],1)
