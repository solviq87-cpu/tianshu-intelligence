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

    def test_legacy_index_same_window_and_no_pool_writes(self):
        from tianshu.history_scan import attach_legacy_conditions
        from tianshu.history_local import _RECORD
        day = "2026-12-21"
        row = dict(code="000001.SZ", observed=["既有规则"])
        market = dict(day=day, rows=[row])
        points = [dict(time=f"2026-12-{i:02d}", high=11, low=10, open=10, close=10,
                       volume=100 if i<21 else 50) for i in range(1,22)]
        raw = b"".join(_RECORD.pack(int(v["time"].replace("-", "")), 1000, 1100, 1000,
                                   1000, 1000., v["volume"], 0) for v in points)
        attach_legacy_conditions(market, {}, {row["code"]: (raw, row)})
        clipped = market["legacy_conditions"]
        self.assertEqual(clipped["5:4 33:2"]["hits"], 1)
        self.assertNotIn("1:2 6:2 13:3 17:2 23:4 42:2", clipped)
        self.assertEqual(row["observed"], ["既有规则"])
        study = dict(rows=[dict(entity="SZ:stock:000001", points=points)])
        attach_legacy_conditions(market, study, {})
        self.assertEqual(clipped, market["legacy_conditions"])
        with self.assertRaises(ValueError):
            attach_legacy_conditions(market, study, {row["code"]: (raw, row)})
        earlier = dict(day="2026-12-20", rows=[dict(code=row["code"])])
        attach_legacy_conditions(earlier, study, {})
        self.assertFalse(earlier["legacy_conditions"])
        self.assertNotIn("legacy_checks", earlier["rows"][0])
