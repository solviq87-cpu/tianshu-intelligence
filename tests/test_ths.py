"""Fictional protocol envelopes only. Never read credentials or contact a service."""
from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest import TestCase

from tianshu import ths
from tools.verify_daily import CHINA

AT = datetime(2026, 9, 30, 15, 8, tzinfo=CHINA)
DAY = "2026-09-30"
A, B = "SZ:stock:990099", "SH:stock:990098"


def fixture(kind, entities, at, *, price=102, prior=100, volume=100000, amount=10200000,
            stage="final", batch=False):
    ms = int(at.timestamp() * 1000)
    day = int(datetime.combine(at.astimezone(CHINA).date(), time.min, CHINA).timestamp() * 1000)
    records = []
    for entity in entities:
        code = entity[-6:] + "." + entity[:2]
        fields = dict(open_price=price, low_price=price, high_price=price, turnover=amount, volume=volume)
        if kind == "daily":
            row = dict(fields, date_ms=day, close_price=price)
            records.append(dict(thscode=code, timestamp=ms, item=[row]))
        elif kind == "snapshot":
            records.append(dict(fields, thscode=code, ticker=entity[-6:], last_price=price,
                                prev_price=prior, price_change=price-prior, price_change_ratio_pct=None))
        elif kind == "auction":
            records.append(dict(thscode=code, ticker=entity[-6:], name="合成证券", auction_price=price,
                                auction_pct=None, auction_volume=volume, auction_amount=amount,
                                auction_unmatched=0, auction_turnover_pct=1, auction_yesterday_ratio_pct=50,
                                auction_volume_ratio=2, pre_close_price=prior,
                                open_price=price if stage == "final" else None, last_price=price, float_market_cap=None))
        else:
            raise AssertionError(kind)
    if kind == "daily":
        if len(entities) == 1 and not batch:
            data = dict(timestamp=ms, item=records[0]["item"])
        else:
            data = dict(interval="1d", adjust="none", item=records)
    else:
        data = dict(timestamp=ms, total=len(entities), item=records)
        if kind == "auction":
            data.update(auction_phase=stage, data_status="ready")
    return dict(code=0, message="success", request_id="fictional-case", data=data)


class FinancialApiTests(TestCase):
    def test_explicit_identity_daily_window_and_no_automatic_adjustment(self):
        url, query = ths.request("daily", [A], DAY)
        self.assertTrue(url.endswith("/prices/historical"))
        self.assertEqual(query, dict(thscode="990099.SZ", interval="1d", adjust="none",
                                      start=1790697600000, end=1790783999999))
        self.assertTrue(ths.request("daily", [A], DAY, batch=True)[0].endswith("/historical-batch"))
        self.assertEqual(ths.request("snapshot", [A, B], DAY)[1], {"thscodes": "990099.SZ,990098.SH"})
        self.assertEqual(ths.request("auction", [B], DAY, stage="live")[1]["stage"], "live")
        for kind, codes, options in (("daily", [A], {"start": "2016-09-29"}), ("daily", [A, A], {}),
                                     ("snapshot", [], {}), ("snapshot", ["990099"], {}),
                                     ("auction", [B], {"stage": "trade"}),
                                     ("daily", [f"SH:stock:99{n:04d}" for n in range(11)], {}),
                                     ("auction", [f"SH:stock:99{n:04d}" for n in range(101)], {})):
            with self.assertRaises(ValueError):
                ths.request(kind, codes, DAY, **options)

    def test_latest_daily_timestamp_cannot_supply_earlier_time_or_reference_price(self):
        payload = fixture("daily", [A], AT)
        records = payload["data"]["item"]
        records.insert(0, dict(records[0], date_ms=records[0]["date_ms"]-86400000))
        prior, last = ths.parse("daily", [A], DAY, 200, payload, AT, start="2026-09-29")["items"]
        self.assertIsNone(prior["source_time"])
        self.assertIsNone(last["reference_close_cny"])
        self.assertEqual((last["source_time"], last["trade_date"], last["close_cny_unadjusted"]),
                         (AT.isoformat(), DAY, 102))
        payload["data"]["timestamp"] = records[-1]["date_ms"]
        result = ths.parse("daily", [A], DAY, 200, payload, AT, start="2026-09-29")
        self.assertIsNone(result["items"][-1]["source_time"])
        with self.assertRaises(ValueError):
            ths.parse("daily", [A], DAY, 200, payload, AT)

    def test_empty_does_not_implicitly_complete_a_batch(self):
        payload = fixture("daily", [A, B], AT)
        groups = payload["data"]["item"]
        groups.pop()
        groups[0].update(timestamp=None, item=[])
        result = ths.parse("daily", [A, B], DAY, 200, payload, AT)
        self.assertEqual((result["missing"], result["empty"], result["items"]), ([B], [A], []))
        for key, value in (("adjust", "forward"), ("interval", "1w"), ("item", groups*2)):
            with self.assertRaises(ValueError):
                ths.parse("daily", [A, B], DAY, 200, dict(payload, data=payload["data"] | {key:value}), AT)

    def test_timestamp_units_and_snapshot_identity(self):
        sample = fixture("snapshot", [A], AT, volume=Decimal("100000.00"))
        row, = ths.parse("snapshot", [A], DAY, 200, sample, AT)["items"]
        self.assertEqual((row["reference_close_cny"], row["price_cny_unadjusted"], row["source_time"]),
                         (100, 102, AT.isoformat()))
        self.assertEqual((row["amount_cny"], row["volume_shares"]), (10200000, 100000))
        more = ths.parse("snapshot", [A, B], DAY, 200, sample, AT)
        self.assertIsNone(more["items"][0]["source_time"])
        self.assertEqual(more["missing"], [B])
        for count in (True, 0, 8):
            with self.subTest(total=count), self.assertRaises(ValueError):
                ths.parse("snapshot", [A], DAY, 200, dict(sample, data=dict(sample["data"], total=count)), AT)
        multiple = ths.parse("snapshot", [A, B], DAY, 200, fixture("snapshot", [A, B], AT), AT)
        self.assertEqual(multiple["ready_time"], AT.isoformat())
        self.assertEqual([row["source_time"] for row in multiple["items"]], [None, None])
        for bad in (AT + timedelta(seconds=1), AT - timedelta(days=1)):
            with self.assertRaises(ValueError):
                ths.parse("snapshot", [A], DAY, 200, fixture("snapshot", [A], bad), AT)
        for key, value in (("ticker", "990098"), ("thscode", "990099.SH"), ("volume", Decimal(".5")),
                           ("turnover", 1020), ("open_price", 103), ("price_change", 3), ("prev_price", True),
                           ("price_change_ratio_pct", -20), ("price_change_ratio_pct", Decimal("0.02"))):
            case = fixture("snapshot", [A], AT)
            case["data"]["item"][0][key] = value
            with self.assertRaises(ValueError):
                ths.parse("snapshot", [A], DAY, 200, case, AT)

    def test_auction_assembly_is_never_a_matching_or_source_timestamp(self):
        for stage in ("live", "final"):
            at = AT.replace(hour=9, minute=22 if stage == "live" else 26)
            data = fixture("auction", [A], at, stage=stage)
            result = ths.parse("auction", [A], DAY, 200, data, at, stage=stage)
            row, = result["items"]
            self.assertEqual((result["assembled_at"], result["auction_phase"]), (at.isoformat(), stage))
            self.assertEqual((row["reference_close_cny"], row["auction_price_cny"], row["auction_turnover_pct"]),
                             (100, 102, 1))
            self.assertIsNone(row["source_time"])
            data["data"].update(data_status="not_ready", total=0, item=[])
            waiting = ths.parse("auction", [A], DAY, 200, data, at, stage=stage)
            self.assertEqual((waiting["missing"], waiting["items"]), ([A], []))

    def test_error_classes_do_not_echo_vendor_text(self):
        for status, code, reason in ((429, 4001, "rate_limited"), (429, 4001, "daily_limited"),
                                     (200, 2004, "denied"), (200, 3002, "not_ready"), (502, 5002, "unavailable"),
                                     (200, 1003, "invalid"), (200, False, "invalid"), (302, 0, "invalid")):
            error = dict(code=code, request_id="example", data=None, message=reason if code == 4001 else "private")
            with self.assertRaises(ths.ServiceError) as caught:
                ths.parse("daily", [A], DAY, status, error, AT)
            self.assertEqual(caught.exception.reason, reason)
            self.assertNotIn("private", str(caught.exception))
