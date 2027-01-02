import json
from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch

from tianshu.history_market import snapshot


class MarketPages(TestCase):
    def read(self, more=False, duplicate=False):
        codes = ["600001.SH", "000001.SZ", "920001.BJ"]
        roster = dict(ErrorId="0", Value=[dict(Code=k, Name="样本") for k in codes])
        entry = dict(ErrorId="0", Date=["20261231"], Time=["0"], ForwardFactor=["1.00"],
                     Open=["10"], Close=["10"], High=["10"], Low=["10"],
                     Volume=["10000"], Amount=["10.00"])
        page = dict(ErrorId="0", has_more=more, KlinePaged=True, stock_total=3,
                    KlineTotal=dict.fromkeys(codes, 1), Value=dict(zip(codes, [
                        entry, dict(entry, Amount=["1.00"]), dict(entry, Date=["20261230"])])))
        files = {k: json.dumps(dict(result=v)).encode() for k, v in (("n", roster), ("p", page))}
        pages = [["p", sha256(files["p"]).hexdigest()]] * (2 if duplicate else 1)
        spec = dict(names="n", market_pages=dict(roster=sha256(files["n"]).hexdigest(), pages=pages))
        with patch("tianshu.history_market.private_read", side_effect=files.__getitem__):
            return snapshot(spec, "2026-12-31", [])

    def test_isolated_errors(self):
        market = self.read()
        self.assertEqual(market["counts"], {"有成交": 1, "量额冲突": 1, "字段待核": 1})
        row, = [r for r in market["rows"] if "close" in r]
        self.assertTrue(row["price_check"])
        self.assertEqual(row["amount_display_cny"], 100000)
        self.assertNotIn("eligible", row)

    def test_page_integrity(self):
        with self.assertRaises(ValueError):
            self.read(more=True)
        with self.assertRaises(ValueError):
            self.read(duplicate=True)
