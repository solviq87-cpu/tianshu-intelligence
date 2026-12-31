import json
import subprocess
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from contracts.observation import validate_observation
from tools.verify_daily import daily_measures, feed_host, verify_daily

ROOT = Path(__file__).resolve().parents[1]
SH = "SH:stock:000000"
SZ = "SZ:stock:000000"


def observation(key, price):
    return {
        "schema_version": 0, "entity_id": key, "source": "synthetic",
        "source_time": "2020-01-02T07:00:00Z",
        "received_time": "2020-01-02T15:00:01+08:00",
        "quality": "available",
        "payload": {"batch_id": "sample-A", "trade_status": "traded",
                    "reference_close_cny": 9 if key == SH else 12, "entity_id": key, "trade_date": "2020-01-02",
                    "close_cny_unadjusted": price},
    }


class DailyAcceptanceTests(unittest.TestCase):
    def setUp(self):
        self.ref = {
            "session_close": "2020-01-02T15:00:00+08:00",
            "as_of": "2020-01-02T07:05:00Z", "source": "synthetic",
            "closes": {SH: 10, SZ: 11}, "batch_id": "sample-A",
            "reference_closes": {SH: 9, SZ: 12},
        }
        self.sh = observation(SH, 10)
        self.sz = observation(SZ, 11)

    def test_envelope_rejects_silent_normalization(self):
        for patch in [
            {"entity_id": SH + "\n"}, {"source": " synthetic"},
            {"source_time": "2020-01-02T15:00:00+07:60"},
            {"source_time": "2020-01-02T07:00:01.0000001Z"},
            {"received_time": "2020-01-02T07:00:01+00:00:30"},
        ]:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                validate_observation(self.sh | patch)

    def test_match_by_identity_in_any_order(self):
        verify_daily(self.ref, [self.sz, self.sh])
        verify_daily(self.ref, [self.sh, self.sz])

    def test_matching_prices_do_not_make_a_relay_independent(self):
        rows = [self.sh, self.sz]
        with self.assertRaises(ValueError):
            verify_daily(self.ref, rows, require_independent=True)
        origin = dict(upstream="test-original", evidence_ref="primary-file")
        bench = dict(source="test-reader", upstream="test-external", evidence_ref="other-file",
                     batch_id="other-batch", trade_date="2020-01-02",
                     source_time=self.ref["session_close"], received_time=self.ref["as_of"],
                     known_at=self.ref["as_of"])
        ref = self.ref | {"quote_origin": origin, "benchmark": bench}
        verify_daily(ref, rows, require_independent=True)
        shared = ref | {
            "quote_origin": origin | {"upstream": "https://quotes.example/close"},
            "benchmark": bench | {"upstream": "quotes.example:443/history"},
        }
        with self.assertRaisesRegex(ValueError, "共用上游"):
            verify_daily(shared, rows, require_independent=True)
        for opaque in ("AShareAPI", "api.ashareapi.com", "ashareapi-quote", "multi", "TickFlow",
                       "https://api.tickflow.org/v1/quotes", "tickflow-quotes", "TickFlow.free()"):
            with self.subTest(opaque=opaque), self.assertRaisesRegex(ValueError, "聚合观察"):
                verify_daily(ref | {"benchmark": bench | {"upstream": opaque}}, rows, require_independent=True)
            with self.subTest(primary=opaque), self.assertRaisesRegex(ValueError, "聚合观察"):
                verify_daily(ref | {"quote_origin": origin | {"upstream": opaque}}, rows, require_independent=True)
        for host in ("TickFlow", "tickflow.org", "api.tickflow.org", "HK-API。TickFlow。org."):
            self.assertEqual(feed_host(host), "tickflow")
        self.assertIsNone(feed_host("tickflow.org.example"))
        # DNS aliases are not two independent prices, even in different files.
        for name, relay in (("SSE", "https://www。sse。com。cn/table"),
                            ("北交所", "www.bse.cn"),
                            ("push2.eastmoney.com", "https://push2his.eastmoney.com/history"),
                            ("东方财富", "akshare-em"),
                            ("efinance", "akshare-em-daily"),
                            ("akshare.stock_individual_fund_flow()", "stock_fund_flow_individual_hist_em"),
                            ("stock_fund_flow_individual", "stock_fund_flow_individual_ths"),
                            ("stock_zh_a_tick_tx_js", "stock_zh_a_tick_tx"),
                            ("stock_zh_kcb_spot", "stock_zh_kcb_spot_sina"),
                            ("easyquotation-sina", "sina.com.cn"),
                            ("akshare-tencent-daily", "qt.gtimg.cn"),
                            ("qt.gtimg.cn", "web.ifzq.gtimg.cn"),
                            ("腾讯财经", "stock.finance.qq.com"),
                            ("hq.sinajs.cn", "finance.sina.com.cn"),
                            ("mootdx", "pytdx"),
                            ("通达信", "www.tdx.com.cn"),
                            ("BaoStock", "www.baostock.com"),
                            ("同花顺", "fuyao.aicubes.cn"),
                            ("www.10jqka.com.cn", "同花顺扶摇"),
                            ("cninfo", "www.cninfo.com.cn"),
                            ("SZSE", "www｡sse｡org｡cn.:443/quotes"),
                            ("深交所", "WWW．SZSE．CN。"),
                            ("行情.example", "https://" + "行情.example".encode("idna").decode("ascii")),
                            ("test-original", "https://TEST-ORIGINAL:443/prices")):
            with self.subTest(relay=relay), self.assertRaisesRegex(ValueError, "共用上游"):
                verify_daily(ref | {"quote_origin": origin | {"upstream": name},
                                    "benchmark": bench | {"upstream": relay}}, rows, require_independent=True)
        for host in ("www%2esse.com.cn", "https://unknown/report", "https:///missing", "quotes.example.."):
            with self.subTest(host=host), self.assertRaises(ValueError):
                verify_daily(ref | {"benchmark": bench | {"upstream": host}}, rows, require_independent=True)
        for patch in [
            {"source": "SYNTHETIC"}, {"source": "test-original"},
            {"upstream": "synthetic"}, {"upstream": "ＴＥＳＴ-original"},
            {"upstream": "unknown"}, {"upstream": "未知"}, {"evidence_ref": ""},
            {"evidence_ref": "primary-file"}, {"batch_id": "sample-A"},
            {"source_time": "2020-01-02"}, {"source_time": None},
            {"known_at": "2020-01-02T14:59:59+08:00"},
            {"received_time": "2020-01-02T15:05:01+08:00"},
        ]:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                verify_daily(ref | {"benchmark": bench | patch}, rows, require_independent=True)

    def test_single_security_reference_and_empty_batch(self):
        one = self.ref | {"closes": {SH: 10}, "reference_closes": {SH: 9}}
        verify_daily(one, [self.sh])
        with self.assertRaises(ValueError):
            verify_daily(self.ref | {"closes": {}, "reference_closes": {}}, [])

    def test_measured_yuan_and_basis_points_do_not_round_to_summary_values(self):
        parts = dict(auction_cny=4_999_000, after_hours_cny=Decimal("999.999"), total_wan_cny=500)
        stock = dict(amount_parts=parts, amount_unit="CNY", turnover_bp=199)
        self.assertEqual(daily_measures(stock), (Decimal("4999999.999"), Decimal("1.99")))
        self.assertEqual(daily_measures(stock | {"turnover_bp": 0})[1], 0)
        self.assertEqual(daily_measures(stock | {"turnover_bp": None})[1], None)
        for missing in parts:
            incomplete = {k: v for k, v in parts.items() if k != missing}
            self.assertIsNone(daily_measures(stock | {"amount_parts": incomplete})[0])
        for patch in ({"amount": 5_000_000}, {"amount_unit": "万元"}, {"turnover_pct": 199},
                      {"turnover_bp": True}, {"turnover_bp": Decimal("1.99")},
                      {"amount_parts": parts | {"after_hours_cny": -1}},
                      {"amount_parts": {"auction_cny": -1}},
                      {"amount_parts": parts | {"auction_cny": Decimal("4.0009")}},
                      {"amount_parts": parts | {"total_wan_cny": 499}},
                      {"amount_parts": parts | {"other": 0}}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                daily_measures(stock | patch)

    def test_same_close_is_insufficient(self):
        for patch in [
            {"batch_id": "sample-B"}, {"trade_status": "suspended"},
            {"trade_status": "unknown"}, {"reference_close_cny": 10},
            {"reference_close_cny": None}, {"quality": "conflict"},
            {"adjustment": "forward"}, {"unit": "fen"},
        ]:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                row = self.sh | {"payload": self.sh["payload"] | patch}
                verify_daily(self.ref, [row, self.sz])
        for key in ("reference_close_cny", "batch_id", "trade_status"):
            with self.subTest(missing=key), self.assertRaises(ValueError):
                payload = self.sh["payload"].copy()
                del payload[key]
                verify_daily(self.ref, [self.sh | {"payload": payload}, self.sz])

    def test_inconsistent_reference_even_if_both_prices_agree(self):
        for patch in [{"reference_closes": {SH: 9}}, {"batch_id": " "},
                      {"reference_closes": {SH: 9, SZ: 12, "BJ:stock:000000": 10}}]:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                verify_daily(self.ref | patch, [self.sh, self.sz])
        for bad in [0, -1, True, Decimal("NaN"), Decimal("1e-300000"), Decimal("1e300000")]:
            with self.subTest(value=bad), self.assertRaises(ValueError):
                ref = self.ref | {"reference_closes": {SH: bad, SZ: 12}}
                row = self.sh | {"payload": self.sh["payload"] | {"reference_close_cny": bad}}
                verify_daily(ref, [row, self.sz])

    def test_historical_import_preserves_quote_day(self):
        stamp = "2020-01-02T16:00:00Z"  # Next day in China.
        ref = self.ref | {"as_of": stamp}
        row = self.sh | {"received_time": stamp}
        verify_daily(ref, [row, self.sz])
        with self.assertRaises(ValueError):
            verify_daily(ref, [row | {"source_time": stamp}, self.sz])

    def test_incomplete_or_conflicting_batch(self):
        other = observation("BJ:stock:000000", 11)
        for batch in [
            [], [self.sh], [self.sh, self.sh, self.sz], [self.sh, other],
            [self.sh, self.sz, other], [self.sz, self.sh | {"entity_id": SZ}],
            [observation(SH, 11), observation(SZ, 10)],
        ]:
            with self.subTest(batch=batch), self.assertRaises(ValueError):
                verify_daily(self.ref, batch)

    def test_wrong_identity_even_when_price_matches_and_wrong_date(self):
        for patch in [{"entity_id": SZ}, {"trade_date": "2019-12-31"}]:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                verify_daily(self.ref, [self.sh | {"payload": self.sh["payload"] | patch}, self.sz])

    def test_unusable_or_outside_time_window(self):
        for patch in [
            {"quality": "missing", "payload": None, "source_time": None},
            {"quality": "error", "payload": None}, {"quality": "stale"},
            {"source": "other"}, {"source_time": "2020-01-02T06:59:59.999999Z"},
            {"received_time": "2020-01-02T07:05:00.000001Z"},
        ]:
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                verify_daily(self.ref, [self.sh | patch, self.sz])
        for cutoff in ["2020-01-02T06:59:59Z", "9999-01-01T00:00:00Z"]:
            with self.subTest(cutoff=cutoff), self.assertRaises(ValueError):
                verify_daily(self.ref | {"as_of": cutoff}, [self.sh, self.sz])

    def test_invalid_prices_even_if_both_inputs_agree(self):
        for bad in [0, -1, None, True, "10", Decimal("Infinity"), Decimal("NaN")]:
            with self.subTest(price=bad), self.assertRaises(ValueError):
                ref = self.ref | {"closes": {SH: bad, SZ: 11}}
                verify_daily(ref, [observation(SH, bad), self.sz])

    def test_documented_cli_exact_decimal_and_duplicate_keys(self):
        spec = (ROOT / "contracts/observation.md").read_text(encoding="utf-8")
        # Other sections document independent packets, not inputs to this CLI.
        section = spec.split("## 第一阶段日线核对\n", 1)[1].split("\n## ", 1)[0]
        reference, observations = [part.split("```")[0] for part in section.split("```json")[1:]]
        with TemporaryDirectory() as tmp:
            ref, data = Path(tmp) / "reference.json", Path(tmp) / "observations.json"
            ref.write_text(reference, encoding="utf-8")
            for raw, status in [
                (observations, 0),
                (observations.replace("12.34", "12.34000000000000001"), 1),
                (observations.replace("12.34", "NaN"), 1),
                (observations.replace('"quality":', '"quality":"stale","quality":'), 1),
                (json.dumps({"unexpected": "private-marker"}), 1),
            ]:
                with self.subTest(status=status):
                    data.write_text(raw, encoding="utf-8")
                    result = subprocess.run(
                        [sys.executable, "-m", "tools.verify_daily", ref, data],
                        cwd=ROOT, capture_output=True, text=True,
                    )
                    self.assertEqual(result.returncode, status, result.stderr)
                    self.assertNotIn("private-marker", result.stdout + result.stderr)
                    self.assertNotIn("Traceback", result.stderr)
