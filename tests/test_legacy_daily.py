import unittest
from tianshu.history_technical import archived_components


class Observations(unittest.TestCase):
    def test_boundaries_and_missing_volume(self):
        rows = [dict(high=11, low=10, open=10, close=10, volume=100)]*20
        today = dict(open=10, high=12, low=9, close=10.3, volume=150)
        facts = {f["key"]: f["result"] for f in archived_components(rows+[today], "2")}
        self.assertTrue(facts["48:3"])
        self.assertTrue(facts["15:1 28:0"])
        self.assertTrue(facts["10:2"])
        self.assertTrue(facts["1:2 6:2 13:3 17:2 23:4 42:2"])
        self.assertNotIn("15:1 28:0", {f["key"] for f in archived_components(rows)})
        self.assertFalse(archived_components(rows+[today | dict(volume=None)]))
