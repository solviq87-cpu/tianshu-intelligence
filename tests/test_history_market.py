from unittest import TestCase
from unittest.mock import patch
from tianshu.history_market import read_day, snapshot

DAY = "2025-01-02"


def bar(volume="10000", amount="10.00"):
    return dict(ErrorId="0", Date=["20250102"], Time=["0"], Open=["10"], High=["11"],
                Low=["9"], Close=["10"], Volume=[volume], Amount=[amount], ForwardFactor=["1.000000"])


class MarketHistoryTests(TestCase):
    def test_isolate_zero_missing_and_conflicting_amount(self):
        self.assertEqual(read_day(bar("0", "0"), DAY)["state"], "量额为零")
        self.assertEqual(read_day(bar(amount="8.98"), DAY)["state"], "量额区间冲突")
        self.assertEqual(read_day({"ErrorId": "0", "Value": []}, DAY), {"state": "空回执"})
        with self.assertRaises(ValueError):
            read_day(bar(), "2025-01-03")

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
