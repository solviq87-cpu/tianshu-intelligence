import unittest
from tianshu.market_mood import describe, close_mood, _stats


class Mood(unittest.TestCase):
    def test_hot_and_recovery_can_coexist(self):
        xs = [dict(x=n, y=n) for n in [*range(1, 20), 0, 21]]
        self.assertEqual(describe(xs, ("x", "y")), ("过热", "修复"))
        xs[-1]["y"] = -1
        self.assertEqual(describe(xs, ("x", "y")), (None, "分歧"))
        xs[-1]["x"] = -2
        self.assertEqual(describe(xs, ("x", "y")), ("冰点", "退潮"))

    def test_missing_and_flat(self):
        self.assertEqual(describe([{"x": 5}]*21, ("x",)), (None, None))
        self.assertEqual(describe([{"x": i} for i in range(20)], ("x",)), (None, None))
        self.assertEqual(describe([{"x": i} for i in range(20)]+[{}], ("x",)), (None, None))
        self.assertEqual(close_mood([dict(distribution=_stats([1]*9), sealed=None)]*22),
                         dict(market=(None, None), relay=(None, None)))

    def test_unconfirmed_relay_is_not_zero(self):
        rows = [dict(distribution=_stats(list(range(-20+i, 10+i))), count=30, sealed=i, down_limit=0,
                     promotion_pct=None, previous_sealed_return_pct=None) for i in range(21)]
        self.assertEqual(close_mood(rows)["relay"], (None, None))
        self.assertEqual(close_mood(rows)["market"], ("过热", "升温"))
        self.assertIsNone(_stats([0, 0, 1])["losses"])
        self.assertEqual(_stats([-6, -1, 0, 3])["middle"], -.5)
