"""Synthetic decoded rows only, never downloaded Parquet or signed URLs."""

from decimal import Decimal, localcontext
from unittest import TestCase

from tianshu.facts import _canonical
from tianshu.ths_dump_rows import normalize, reference
from tests.test_ths_market import AT, DAY, ms


DAILY = dict(thscode="600001.SH", currency="CNY", interval="1d", adjusted="none", date_ms=ms(),
             open_price=10.11, high_price=11, low_price=10.0, close_price=Decimal("10.50"),
             volume=1000.0, turnover=10350.50)
EVENT = dict(thscode="600001.SH", ticker="600001", currency="CNY", ex_date_ms=ms(),
             dividend_per_share=.3, per_share_bonus=.1, allotment_ratio=.2, allotment_price=6.5)


class DumpRows(TestCase):
    def test_unadjusted_date_label_and_exact_units_shared_by_increment(self):
        row = normalize("daily-k", DAILY, AT)
        self.assertEqual(row, normalize("daily-k-10d", DAILY, AT))
        self.assertEqual((row["entity_id"], row["trade_date"]), ("SH:stock:600001", DAY))
        self.assertEqual((row["volume_shares"], row["amount_cny"]), (1000, Decimal("10350.50")))
        self.assertIn('"open_cny":10.11', _canonical(row))
        self.assertNotIn("source_time", row)
        self.assertNotIn("reference_close_cny", row)
        for patch in (dict(date_ms=ms()+1), dict(date_ms=ms()//1000), dict(date_ms=ms("2026-12-30")),
                      dict(currency="USD"), dict(thscode="600001.TI"), dict(adjusted="forward"),
                      dict(volume=1000.1), dict(volume=True), dict(volume=2**53), dict(turnover=103.50),
                      dict(close_price=10.50000001), dict(low_price=10.5), dict(high_price=float("inf")),
                      dict(open_price=float("nan")), dict(interval="1m"), dict(close_price="10.5")):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                normalize("daily-k", DAILY | patch, AT)
        with self.assertRaises(ValueError):
            normalize("daily-k", DAILY, AT.replace(tzinfo=None))

    def test_event_ratio_per_share_and_missing_is_not_zero(self):
        action = normalize("adjustment-factors", EVENT, AT)
        self.assertEqual(action["per_share_bonus"], Decimal(".1"))
        with localcontext() as ctx:
            ctx.prec = 3
            self.assertEqual(reference(12, action), 10)
            self.assertEqual(reference(11, action), Decimal("9.230769230769230769230769230769231"))
        for key in ("dividend_per_share", "per_share_bonus", "allotment_ratio", "allotment_price"):
            missing = normalize("adjustment-factors", EVENT | {key: None}, AT)
            self.assertIsNone(missing[key])
            self.assertIsNone(reference(12, missing))
        for patch in (dict(ticker="600002"), dict(ex_date_ms=ms()+1), dict(dividend_per_share=-1)):
            with self.assertRaises(ValueError):
                normalize("adjustment-factors", EVENT | patch, AT)
