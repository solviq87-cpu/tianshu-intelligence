"""Closed synthetic observations only. No private snapshots or feed calls."""
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
import json
import unittest

from tianshu.charts import chart_series, validate_minutes
from tools.verify_daily import CHINA


ENTITY = "SH:stock:990009"
DAY = datetime(2026, 7, 6, tzinfo=CHINA)


def run_for(offset=0, price=10):
    stamp = DAY + timedelta(days=offset, hours=15)
    return {
        "mode": "synthetic", "source": "合成日线", "trade_date": stamp.date().isoformat(),
        "as_of": (stamp + timedelta(minutes=5)).isoformat(),
        "rows": [{"entity_id": ENTITY, "price": str(price), "amount": "10000.012",
                  "source_time": stamp.isoformat(), "received_time": stamp.isoformat(),
                  "bar": {"open": str(price), "close": str(price), "high": str(price + 1),
                          "low": str(price - 1), "volume": "1000"}}],
    }


def minutes():
    series = []
    for start in (570, 780):
        for minute in range(1, 121):
            end = DAY + timedelta(minutes=start + minute)
            series.append(dict(end=end.isoformat(), open=10, high=11, low=9, close=10,
                               volume=4, amount=Decimal("40.000")))
    return {
        "schema_version": 0, "entity_id": ENTITY, "source": "合成分时", "quality": "available",
        "source_time": series[-1]["end"], "received_time": "2026-07-06T15:01:00+08:00",
        "payload": {"entity_id": ENTITY, "trade_date": "2026-07-06", "batch_id": "sample",
                    "trade_status": "traded", "price_basis": "unadjusted", "currency": "CNY",
                    "volume_unit": "share", "upstream": "private-origin", "evidence_ref": "private-index",
                    "known_at": "2026-07-06T15:02:00+08:00", "bars": series}}


def bind(run, packet, *, verified=None, replay=False):
    row = run["rows"][0]
    owner = dict(entity_id=ENTITY, trade_date=run["trade_date"], batch_id="sample")
    known = datetime.fromisoformat(run["as_of"])
    row["minutes"] = validate_minutes(packet, owner, verified or known, known, replay,
                                      price=row["price"], amount=row["amount"], bar=row["bar"])


class ChartTests(unittest.TestCase):
    def test_daily_history_is_point_in_time_and_never_manufactures_a_bar(self):
        first, target = run_for(), run_for(1, 11)
        first["rows"][0].pop("bar")
        target["rows"][0]["bar"].update(source="合成补充行情", source_time="2026-07-07T15:02:00+08:00",
                                         received_time="2026-07-07T15:03:00+08:00")
        first["source"] = "https://example.invalid/private?tag=test"
        other = run_for()
        other["rows"][0]["entity_id"] = "SZ:stock:990002"
        runs = [run_for(2), target, other, first | {"mode": "historical"}, first]
        result = chart_series(runs, target, ENTITY, "day")
        a, b = result["points"]
        self.assertEqual((a["close"], b["close"]), ("10", "11"))
        self.assertEqual((b["source"], b["close_source"]), ("合成补充行情", "合成日线"))
        self.assertEqual((b["source_time"][11:16], b["received_time"][11:16]), ("15:02", "15:03"))
        self.assertEqual((b["time"][11:16], b["close_received_time"][11:16]), ("15:00", "15:00"))
        self.assertEqual(a["source"], a["close_source"])
        self.assertTrue(all(a[k] is None for k in ("open", "high", "low", "volume")))
        self.assertNotIn("private", json.dumps(result))
        self.assertTrue(result["notes"])
        with self.assertRaises(ValueError):
            chart_series(runs, target, "SZ:stock:990002", "day")
        with self.assertRaises(ValueError):
            chart_series(runs + [first], target, ENTITY, "day")
        with self.assertRaises(ValueError):
            chart_series(runs, target, ENTITY, "other")
        self.assertFalse(chart_series(runs, target, ENTITY, "intraday")["points"])

    def test_calendar_coverage_and_exact_aggregates(self):
        runs = [run_for(i, 10 + i) for i in range(5)] + [run_for(7, 17)]
        full, partial = chart_series(runs, runs[-1], ENTITY, "week")["points"]
        self.assertEqual([full[k] for k in ("open", "high", "low", "close", "amount", "volume")],
                         ["10", "15", "9", "14", "50000.060", "5000"])
        self.assertTrue(full["complete"])
        self.assertFalse(partial["complete"])
        day = chart_series(runs, runs[-1], ENTITY, "day")["points"]
        self.assertEqual((day[4]["ma5"], day[5]["ma5"]), ("12", "13.4"))
        del runs[2]
        gap = chart_series(runs, runs[-1], ENTITY, "day")["points"]
        self.assertTrue(gap[2]["break_before"])
        self.assertIsNone(gap[-1]["ma5"])
        for period in ("week", "month", "quarter", "year"):
            result = chart_series(runs, runs[-1], ENTITY, period)
            self.assertTrue(result["notes"])
            self.assertFalse(any(p["complete"] for p in result["points"]))

    def test_published_closures_join_real_observations_but_never_fill_a_missing_session(self):
        from tianshu.chart_evidence import chart_series as projected

        def bar(month, day, price):
            offset = (DAY.replace(month=month, day=day) - DAY).days
            run = run_for(offset, price)
            run["rows"][0].update(status="eligible", pct="0", sector="合成板块")
            return run

        runs = [bar(9, 28, 10), bar(9, 29, 11), bar(9, 30, 12), bar(10, 8, 13), bar(10, 9, 14)]
        daily = projected(runs, runs[-1], ENTITY, "day")["points"]
        self.assertEqual(len(daily), 5)
        self.assertFalse(any(p["break_before"] for p in daily))
        self.assertEqual((daily[-1]["ma5"], daily[-1]["volume_ma5"], daily[-1]["amount_ma5"]),
                         ("12", "1000", "10000.012"))
        weeks = projected(runs, runs[-1], ENTITY, "week")["points"]
        self.assertEqual([(p["count"], p["complete"], p["volume"]) for p in weeks],
                         [(3, True, "3000"), (2, True, "2000")])
        self.assertFalse(projected(runs, runs[-2], ENTITY, "week")["points"][-1]["complete"])
        # October 8 is missing. An equal count on the wrong dates is insufficient.
        runs[-2] = bar(10, 7, 13)
        self.assertFalse(projected(runs, runs[-1], ENTITY, "week")["points"][-1]["complete"])
        del runs[-2]
        last = projected(runs, runs[-1], ENTITY, "day")["points"][-1]
        self.assertTrue(last["break_before"])
        self.assertIsNone(last["ma5"])

    def test_minute_buckets_do_not_bridge_lunch_or_missing_trades(self):
        run, packet = run_for(), minutes()
        bind(run, packet)
        for period, count in (("intraday", 240), ("5m", 48), ("15m", 16), ("30m", 8), ("60m", 4)):
            result = chart_series([run], run, ENTITY, period)
            points = result["points"]
            self.assertEqual(len(points), count)
            self.assertTrue(points[count // 2]["break_before"])
            self.assertIn("T11:30:", points[count // 2 - 1]["time"])
            self.assertEqual(sum(int(p["volume"]) for p in points), 960)
            self.assertNotIn("private", json.dumps(result))
        del packet["payload"]["bars"][119:121]
        bind(run, packet)
        result = chart_series([run], run, ENTITY, "60m")
        self.assertTrue(result["notes"])
        self.assertEqual([p["time"][11:16] for p in result["points"]], ["10:30", "15:00"])
        self.assertTrue(result["points"][1]["break_before"])

    def test_minutes_cannot_consume_post_close_amount_or_shares(self):
        from tests.test_workbench import exchange_fixture
        from tianshu.pipeline import analyze
        from tools.verify_daily import verify_daily

        for source, cap in (("SSE", 500_000), ("SZSE", 500_099), ("parts", None)):
            with self.subTest(source=source):
                data, ref, permit = exchange_fixture("SSE" if source == "parts" else source)
                stock, = data["evidence"]
                entity, end = stock["entity_id"], ref["session_close"]
                if source == "parts":
                    quote, _ = verify_daily(ref, data["observations"])[entity]
                    data["observations"] = [quote]
                    stock.update(amount_unit="CNY", amount_parts=dict(
                        auction_cny=4_998_900, after_hours_cny=1_100, total_wan_cny=500))
                point = dict(end=end, open=10, high=11, low=9, close=11,
                             volume=cap or 500_000, amount=4_998_900)
                stock["minutes"] = dict(schema_version=0, entity_id=entity, quality="available", source="unit-local",
                    source_time=end, received_time=end, payload=dict(
                        entity_id=entity, batch_id=ref["batch_id"], trade_date=stock["trade_date"], known_at=end,
                        currency="CNY", price_basis="unadjusted", volume_unit="share", trade_status="traded",
                        upstream="unit-primary", evidence_ref="private-index", bars=[point]))
                now = datetime.fromisoformat(ref["as_of"])
                row, = analyze(data, ref, now, permit)["rows"]
                self.assertEqual(Decimal(row["amount"]), 5_000_000)
                self.assertEqual(row["minutes"]["bars"][0]["amount"], "4998900")
                point["amount"] += 1
                with self.assertRaisesRegex(ValueError, "分钟"):
                    analyze(data, ref, now, permit)
                if cap:
                    point.update(amount=4_998_900, volume=cap + 1)
                    with self.assertRaisesRegex(ValueError, "分钟"):
                        analyze(data, ref, now, permit)

    def test_minute_identity_units_receipt_and_close_conflicts(self):
        run, packet = run_for(), minutes()
        for patch in ({"batch_id": "other"}, {"entity_id": "SZ:stock:990009"},
                      {"trade_date": "2026-07-07"}, {"trade_status": "suspended"},
                      {"volume_unit": "lot"}, {"price_basis": "adjusted"}, {"currency": "USD"},
                      {"upstream": "https://example.invalid/raw"}, {"evidence_ref": "未知"}):
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                bind(run, packet | {"payload": packet["payload"] | patch})
        for patch in ({"end": "2026-07-06T12:31:00+08:00"}, {"end": "2026-07-07T15:00:00+08:00"},
                      {"end": "2026-07-06T14:59:00+08:00"}, {"high": 12}, {"amount": 45},
                      {"low": 11}, {"volume": True}, {"close": 11}):
            bad = deepcopy(packet)
            bad["payload"]["bars"][-1].update(patch)
            with self.subTest(patch=patch), self.assertRaises(ValueError):
                bind(run, bad)
        with self.assertRaises(ValueError):
            bind(run, packet | {"source_time": "2026-07-06T14:59:59+08:00"})
        tomorrow = DAY + timedelta(days=1)
        late = packet | {"received_time": tomorrow.isoformat()}
        with self.assertRaises(ValueError):
            bind(run, late, verified=tomorrow)
        bind(run, late, replay=True, verified=tomorrow)
