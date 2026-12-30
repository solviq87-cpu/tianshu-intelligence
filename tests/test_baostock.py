"""Synthetic BaoStock CSV, never an actual quote, session or provider connection."""

from decimal import Decimal, localcontext
from unittest import TestCase

from tianshu.baostock import daily_rows


DAY = "2026-12-29"
A, B = "SH:stock:600001", "SZ:stock:000002"
BASE = dict(date=DAY, code="sh.600001", open="10", high="10.40", low="9.80", close="10.30",
            preclose="10.00", volume="1001", amount="10110.10", adjustflag="3",
            turn="0.012345", tradestatus="1")
FULL = dict(BASE, pctChg="3.000000", peTTM="-12", pbMRQ="2", psTTM="1.2", pcfNcfTTM="", isST="0")


def table(*rows, header=None, encoding="gbk"):
    columns = tuple(rows[0]) if header is None else header
    lines = [",".join(columns)] + [",".join(r[k] for k in columns) for r in rows]
    return ("\r\n".join(lines) + "\r\n").encode(encoding)


class BaoStockDaily(TestCase):
    def test_daily_csv_keeps_units_unknown_risk_and_absent_time(self):
        result = daily_rows(table(BASE), DAY, [A, B])
        self.assertEqual(result, {A: dict(entity_id=A, trade_date=DAY, source_time=None,
            open_cny=10, high_cny=Decimal("10.40"), low_cny=Decimal("9.80"),
            close_cny_unadjusted=Decimal("10.30"), reference_close_cny=10, volume_shares=1001,
            amount_cny=Decimal("10110.10"), turnover_pct=Decimal("0.012345"), is_st=None)})
        self.assertEqual(daily_rows(table(header=tuple(BASE)), DAY, [B]), {})

    def test_full_and_selected_fields_reordered_with_explicit_pandas_index(self):
        for index in ("", "index", "Unnamed: 0"):
            rows = [{index: "2", **FULL}, {index: "5", **FULL, "code": "sz.000002", "isST": "1"}]
            result = daily_rows(table(*rows, encoding="utf-8-sig"), DAY, {A, B})
            self.assertIs(result[A]["is_st"], False)
            self.assertIs(result[B]["is_st"], True)
        cols = tuple(k for k in reversed(FULL) if k not in ("turn", "peTTM", "pctChg"))
        row = daily_rows(table(FULL, header=cols), DAY, (A,))[A]
        self.assertIsNone(row["turnover_pct"])
        row = daily_rows(table(dict(FULL, turn="", isST="")), DAY, [A])[A]
        self.assertIsNone(row["is_st"])
        self.assertIsNone(row["turnover_pct"])

    def test_duplicate_conflicts_include_status_and_non_projected_data(self):
        self.assertEqual(daily_rows(table(FULL, dict(FULL, close="10.3000")), DAY, [A]),
                         daily_rows(table(FULL), DAY, [A]))
        for change in (dict(open="10.1"), dict(turn=""), dict(isST="1"), dict(peTTM="11")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                daily_rows(table(FULL, FULL | change), DAY, [A])

    def test_reject_mismatched_identity_day_untradable_or_adjusted(self):
        for change in (dict(code="sz.000002"), dict(code="sh.000001"), dict(code="sz.600001"),
                       dict(code="sh.900001"), dict(code="sz.200001"), dict(code="sh.６００００１"),
                       dict(date="2026-12-28"), dict(tradestatus="0"), dict(adjustflag="2"),
                       dict(adjustflag=""), dict(isST="unknown")):
            code = change.get("code", "")
            entities = [code[:2].upper()+":stock:"+code[3:]] if code and code != "sz.000002" else [A]
            with self.subTest(change=change), self.assertRaises(ValueError):
                daily_rows(table(FULL | change), DAY, entities)
        for day in ("2026-12-27", "2026-10-01", "20261229", "2026-02-30"):
            with self.subTest(day=day), self.assertRaises(ValueError):
                daily_rows(table(dict(BASE, date=day)), day, [A])

    def test_reject_invalid_numbers_units_or_price_conflicts(self):
        for change in (dict(open="0"), dict(close="10.301"), dict(preclose="0"), dict(low="10.05"),
                       dict(high="10.20"), dict(high="Infinity"), dict(volume="0"), dict(volume="10"),
                       dict(volume="1001.1"), dict(amount=""), dict(amount="10110.1001"),
                       dict(amount="1.01"), dict(amount="9111"), dict(amount="11000"),
                       dict(turn="-1"), dict(turn="NaN"), dict(pctChg="-3"), dict(pctChg="0.03"),
                       dict(pctChg="3.000001"), dict(pctChg="3%")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                daily_rows(table(FULL | change), DAY, [A])
        with localcontext() as ctx:
            ctx.prec = 3
            decline = dict(FULL, preclose="10.31", pctChg="-0.096993")
            self.assertEqual(daily_rows(table(decline), DAY, [A])[A]["reference_close_cny"],
                             Decimal("10.31"))

    def test_reject_ambiguous_headers_and_rows(self):
        raw = table(BASE)
        for malformed in (b"", raw.replace(b"volume", b"hand"), raw.replace(b"amount", b"close"),
                          raw.replace(b"open", b"open,unknown"), raw.rstrip()+b",0",
                          raw.replace(b"10.30", b'"10.30'), table({"": "garbage", **BASE})):
            with self.subTest(malformed=malformed), self.assertRaises(ValueError):
                daily_rows(malformed, DAY, [A])
