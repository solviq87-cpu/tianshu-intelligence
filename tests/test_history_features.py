import unittest
from tianshu.history_features import diagnostics


class FeatureTests(unittest.TestCase):
    def test_full_and_partial(self):
        rows = [dict(open=i, high=i+1, low=i-1, close=i, volume=i*100) for i in range(10, 71)]
        result = diagnostics(rows)["values"]
        self.assertEqual(len(result), 157)
        self.assertNotIn("VWAP0", result)
        self.assertAlmostEqual(result["ROC60"], 10/70)
        self.assertAlmostEqual(result["BETA60"], 1/70)
        self.assertAlmostEqual(result["MA5"], 68/70)
        self.assertAlmostEqual(result["RSQR60"], 1)
        self.assertAlmostEqual(result["RESI20"], 0)
        self.assertEqual(result["RANK5"], 1)
        self.assertNotIn("ROC60", diagnostics(rows[1:])["values"])
        rows[-2]["volume"] = None
        short = diagnostics(rows)["values"]
        self.assertNotIn("VMA5", short)
        self.assertIn("MA5", short)
        rows[-3]["close"] = None
        self.assertNotIn("MA5", diagnostics(rows)["values"])

    def test_constant_and_ties(self):
        rows = [dict(open=10, high=10, low=10, close=10, volume=10)]*61
        v = diagnostics(rows)["values"]
        self.assertNotIn("RSQR20", v)
        self.assertNotIn("CORR5", v)
        self.assertEqual(v["RANK5"], .6)
        self.assertEqual(v["IMAX5"], .2)
        self.assertEqual(v["IMIN5"], .2)
        self.assertNotIn("CORD5", v)

    def test_comparison_identity_and_short_window(self):
        rows = [dict(open=i, high=i+2, low=i-1, close=i+1, volume=100*i) for i in range(10, 41)]
        result = diagnostics(rows)
        v = result["comparisons"]
        self.assertAlmostEqual(v["TA_LINEARREG"], 41)
        self.assertAlmostEqual(v["TA_MOM"], 10)
        self.assertAlmostEqual(v["GT139"], -1)
        self.assertEqual(v["WQ6"], v["GT139"])
        self.assertEqual(v["GT126"], v["TA_TYPPRICE"])
        self.assertAlmostEqual(v["GT58"], result["values"]["CNTP20"]*100)
        self.assertAlmostEqual(v["GT18"]*result["values"]["ROC5"], 1)
        self.assertNotIn("GT58", diagnostics(rows[-20:])["comparisons"])
        self.assertNotIn("WQ54", diagnostics([dict(open=1, high=1, low=1, close=1)])["comparisons"])

    def test_post_observation_path_requires_exact_dates(self):
        from tianshu.history_features import followup
        rows = [dict(time=str(i), close=10+i) for i in range(6)]
        index = [(str(i), 20+i) for i in range(6)]
        one, five, ten = followup(rows, index, "0")
        self.assertIsNone(one["volatility"])
        self.assertEqual(five["difference"], 25)
        self.assertNotIn("change", ten)
        self.assertNotIn("difference", followup(rows, index[1:], "0")[1])
        rows[-1]["close"] = None
        self.assertEqual(one, followup(rows, index, "0")[0])
        self.assertNotIn("change", followup(rows, index, "0")[1])
