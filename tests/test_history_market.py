import json
from hashlib import sha256
from unittest import TestCase
from unittest.mock import patch
from tianshu.history_market import read_day, snapshot, market_config

DAY = "2025-01-02"


def bar(volume="10000", amount="10.00"):
    return dict(ErrorId="0", Date=["20250102"], Time=["0"], Open=["10"], High=["11"],
                Low=["9"], Close=["10"], Volume=[volume], Amount=[amount], ForwardFactor=["1.000000"])


class MarketHistoryTests(TestCase):
    def test_isolate_zero_missing_and_conflicting_amount(self):
        self.assertEqual(read_day(bar("0", "0"), DAY, "609991.SH")["state"], "量额为零")
        self.assertEqual(read_day(bar(amount="8.98"), DAY, "609991.SH")["state"], "量额区间冲突")
        self.assertEqual(read_day({"ErrorId": "0", "Value": []}, DAY, "609991.SH"), {"state": "空回执"})
        with self.assertRaises(ValueError):
            read_day(bar(), "2025-01-03", "609991.SH")

    def test_row_and_batch_failures_do_not_suppress_verified_neighbours(self):
        codes = ["609991.SH", "609992.SH", "609993.SH"]
        roster = dict(ErrorId="0", Value=[dict(Code=c, Name="样本") for c in codes])
        values = {codes[0]: bar(), codes[1]: bar("0", "0"), codes[2]: {}}
        page = dict(ErrorId="0", Value=values, KlineTotal=dict.fromkeys(codes, 1),
                    KlinePaged=True, has_more=False, stock_total=3, stock_page_count=3,
                    next_stock_page_index=3, stock_page_index=0, stock_page_size=3)
        with patch("tianshu.history_market.pinned", side_effect=[
                {"result": roster}, {"result": page}, ValueError()]):
            result = snapshot(dict(day=DAY, roster=["master", "id"], days=[["page","a"],["page","b"]],
                                   profiles=[]))
        stats = result["stats"]
        self.assertEqual((stats["accepted"], stats["failed"], stats["shares"]), (1, 1, 10000))
        self.assertEqual(stats["wan"], "10.00")
        self.assertEqual([r["state"] for r in result["rows"]], ["有成交记录", "量额为零", "重复或异常"])
        self.assertTrue(all("signal_id" not in row and "prior" not in row for row in result["rows"]))


class MarketPages(TestCase):
    def read(self, more=False, duplicate=False):
        codes = ["600001.SH", "000001.SZ", "920001.BJ"]
        roster = dict(ErrorId="0", Value=[dict(Code=k, Name="样本") for k in codes])
        entry = dict(ErrorId="0", Date=["20250102"], Time=["0"], ForwardFactor=["1.00"],
                     Open=["10"], Close=["10"], High=["10"], Low=["10"],
                     Volume=["10000"], Amount=["10.00"])
        page = dict(ErrorId="0", has_more=more, KlinePaged=True, stock_total=3,
                    KlineTotal=dict.fromkeys(codes, 1), Value=dict(zip(codes, [
                        entry, dict(entry, Amount=["1.00"]), dict(entry, Date=["20250101"])])))
        files = {k: json.dumps(dict(result=v)).encode() for k, v in (("n", roster), ("p", page))}
        pages = [["p", sha256(files["p"]).hexdigest()]] * (2 if duplicate else 1)
        spec = dict(names="n", market_pages=dict(roster=sha256(files["n"]).hexdigest(), pages=pages))
        with patch("tianshu.history_market.private_read", side_effect=files.__getitem__):
            return snapshot(market_config(spec, {"day": "2025-01-02"}))

    def test_isolated_errors(self):
        market = self.read()
        self.assertEqual(market["stats"]["counts"], {"有成交记录": 1, "量额区间冲突": 1, "重复或异常": 1})
        row, = [r for r in market["rows"] if "price_check" in r]
        self.assertTrue(row["price_check"])
        self.assertEqual(float(row["amount_display_cny"]), 100000)
        self.assertNotIn("eligible", row)

    def test_page_integrity(self):
        self.assertEqual(self.read(more=True)["stats"]["failed"], 1)
        self.assertEqual(self.read(duplicate=True)["stats"]["accepted"], 0)
