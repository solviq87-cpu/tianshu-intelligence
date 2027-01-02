import unittest
from tianshu.history_features import _comparisons


class PaperWindows(unittest.TestCase):
    def test_piecewise(self):
        bars = [(10, 11, 9, 10, 1)]*21
        def case(old):
            return _comparisons([(old,old+1,old-1,old,1)]+bars[1:])
        self.assertEqual(case(9)["WQ49"], 0)
        self.assertEqual(case(9)["WQ51"], 1)
        self.assertEqual(case(9.5)["WQ51"], 0)
        self.assertEqual(case(8.99)["WQ49"], 1)
        self.assertEqual(case(12.5)["WQ46"], 0)
        self.assertEqual(case(12.51)["WQ46"], -1)
        self.assertNotIn("WQ49", _comparisons(bars[1:]))

    def test_zero_denominator_and_sign(self):
        bars = [(i,i+1,i-1,i,50) for i in range(3,23)]
        v = _comparisons(bars)
        self.assertEqual(v["WQ9"], 1)
        self.assertEqual(v["WQ23"], -2)
        self.assertEqual(v["WQ53"], 0)
        bars[-10] = (13, 14, 13, 13, 50)
        self.assertNotIn("WQ53", _comparisons(bars))
