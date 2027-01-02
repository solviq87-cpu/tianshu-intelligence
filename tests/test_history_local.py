from unittest import TestCase
from unittest.mock import patch
from datetime import date, timedelta
import struct

from tianshu.history_local import checked_window, attach_status, attach_fields


class LocalHistoryTests(TestCase):
    def test_window(self):
        days = [int((date(2025,1,1)+timedelta(days=i)).strftime("%Y%m%d")) for i in range(103)]
        raw = b"".join(struct.pack("<5If2I", d, 1000, 1100, 900, 1000, 100000, 10000, 0) for d in days)
        row = dict(state="有成交记录", shares=10000, wan="10", opening="10", high="11", low="9", close="10")
        self.assertEqual(checked_window(raw, days, row)["ma20"], 10)
        for bad, dates, quote in [(raw[:-1], days, row), (raw, days[::-1], row),
                                  (raw, days, dict(row, shares=1)), (raw, days, dict(row, close="11"))]:
            with self.assertRaises(ValueError):
                checked_window(bad, dates, quote)

    def test_status_is_independent(self):
        market = dict(day="2025-01-02", rows=[dict(code="600001.SH", name="样本", shares=10)])
        packet = dict(day=market["day"], method="query_all_stock", error_code="0",
                      fields=["code","tradeStatus","code_name"], started_utc="2025-01-03T01:00:00Z",
                      received_utc="2025-01-03T01:00:01Z", rows=[["sh.600001","0","样本"]])
        with patch("tianshu.history_local.pinned", return_value=packet):
            attach_status(market, ["p","d"])
            self.assertEqual(market["rows"][0]["roster_status"], "停牌与成交冲突")
            packet["rows"][0][2] = "异名"
            attach_status(market, ["p","d"])
            self.assertEqual(market["rows"][0]["roster_status"], "简称待核")

    def test_fields(self):
        market = dict(day="2025-01-02", rows=[dict(code="600001.SH", state="有成交记录")])
        item = dict(HqDate="20250102", Ltsz="5.20", Zsz="10.00", fHSL="1.20", Zjl_HB="0.00")
        with patch("tianshu.history_market.read_page", return_value={"Value":{"600001.SH":item}}):
            attach_fields(market, [["p","d"]])
            extra = market["rows"][0].pop("extra")
            self.assertEqual(extra["float_cap_cny"], "520000000.00")
            self.assertNotIn("main_inflow_cny", extra)
            item["HqDate"] = "20250101"
            attach_fields(market, [["p","d"]])
            self.assertNotIn("extra", market["rows"][0])

    def test_short_tail_no_invented_ma(self):
        raw = b"".join(struct.pack("<5If2I", d, 1000, 1100, 900, 1000, 100000, 10000, 0)
                       for d in (20250102,20250103))
        row = dict(state="有成交记录", shares=10000, wan="10", opening="10", high="11", low="9", close="10")
        with self.assertRaises(ValueError):
            checked_window(raw,[20250102,20250103],row)
        summary = checked_window(raw,[20250102,20250103],row,partial=True)
        self.assertIsNone(summary["ma20"])
        self.assertIsNone(summary["drawdown"])

    def test_undated_snapshot_stays_a_hint(self):
        from tianshu.history_local import attach_prior
        row = dict(code="600001.SH", extra={"page":1}, shares=10000, wan="10",
                   opening="10", high="11", low="9", close="10")
        market = dict(rows=[row])
        item = dict(Now="10", Max="11", Min="9", Open="10", Volume="100", Amount="10", LastClose="9.80")
        with patch("tianshu.history_market.read_page", return_value={"Value":{"600001.SH":item}}):
            attach_prior(market, [["p","d"]])
            self.assertEqual(row.pop("prior_hint")["value"], "9.80")
            self.assertNotIn("reference_close_cny",row)
            item["Volume"]="98"
            attach_prior(market, [["p","d"]])
            self.assertNotIn("prior_hint",row)
