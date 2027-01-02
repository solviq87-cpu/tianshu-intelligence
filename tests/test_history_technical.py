import unittest
from tianshu.history_features import diagnostics


class DailyTechnical(unittest.TestCase):
    def test_vectors_and_missing_volume(self):
        pts = [dict(open=i, high=i+1, low=i-1, close=i+.5, volume=100) for i in range(2, 64)]
        result = diagnostics(pts)
        v = result["comparisons"]
        self.assertEqual(len([k for k in v if k.startswith("TA_")]), 50)
        self.assertAlmostEqual(v["TA_EMA"], 54)
        self.assertAlmostEqual(v["TA_TEMA"], 63.5)
        self.assertAlmostEqual(v["TA_MACD"][0], 7)
        self.assertEqual(v["TA_AROON"], [0, 100])
        self.assertEqual(v["TA_BBANDS"][1], v["TA_SMA"])
        self.assertEqual(v["TA_RSI"], 100)
        self.assertEqual(v["TA_CDLDOJI"], 0)
        self.assertTrue(result["components"])
        pts[-1]["volume"] = None
        r = diagnostics(pts)
        self.assertNotIn("TA_OBV", r["comparisons"])
        self.assertFalse(r["components"])

    def test_lookback_and_no_flat_division(self):
        pts = [dict(open=10, high=10, low=10, close=10, volume=10)]*61
        v = diagnostics(pts)["comparisons"]
        for k in ("TA_WILLR", "TA_CCI", "TA_CORREL", "TA_BETA", "TA_ADX"):
            self.assertNotIn(k, v)
        self.assertNotIn("TA_TEMA", diagnostics(pts[:57])["comparisons"])
        self.assertNotIn("TA_CDLHAMMER", diagnostics(pts[:11])["comparisons"])
        self.assertNotIn("TA_MACD", diagnostics(pts[:33])["comparisons"])
