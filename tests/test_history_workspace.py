"""Regression checks for private research in the empty official workspace."""
import hashlib
import json
from unittest import TestCase
from unittest.mock import patch

from tianshu.history_workspace import components, industries


class HistoryWorkspaceTests(TestCase):
    def test_price_only_never_grants_membership(self):
        rows = [dict(open_cny=10, low_cny=10, high_cny=10, close_cny_unadjusted=10,
                     volume_shares=100, amount_cny=1000) for _ in range(61)]
        rows[-1].update(high_cny=12, close_cny_unadjusted=12, volume_shares=200)
        facts = components(rows)
        self.assertTrue(facts["量化发现"][0]["hit"])
        self.assertEqual(facts["全部命中"], facts["量化发现"])
        self.assertEqual(len(facts["十四条件"]), 14)
        self.assertIsNone(facts["十四条件"][10]["hit"])
        self.assertNotIn("eligible", json.dumps(facts))
        rows[-2]["volume_shares"] = None
        changed = components(rows)
        self.assertIsNone(changed["量化发现"][0]["hit"])
        self.assertTrue(changed["十四条件"][1]["hit"])
        rows[-1]["close_cny_unadjusted"] = None
        self.assertEqual(components(rows), {})

    def test_missing_corrupt_or_conflicting_industry_is_not_guessed(self):
        def packet(label):
            data = {"609999.SH": dict(Name="样本", rs_hycode_sim="G", rs_hyname=label)}
            return json.dumps(dict(result=dict(ErrorId="0", Value=data))).encode()

        pages = {key: packet(key) for key in ("甲", "乙")}
        inputs = [[k, hashlib.sha256(v).hexdigest()] for k, v in pages.items()]
        with patch("tianshu.history_workspace.private_read", side_effect=pages.__getitem__):
            for files, name, expected in ((inputs[:1], "样本", "甲"), (inputs, "样本", None),
                                           (inputs[:1], "异名", None), ([["甲", "bad"]], "样本", None)):
                row = dict(entity="SH:stock:609999", name=name)
                industries([row], files, [])
                self.assertEqual(row.get("industry", {}).get("name"), expected)
