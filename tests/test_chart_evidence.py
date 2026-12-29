"""Synthetic corporate actions, bids and asks. No market-data client."""
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
import json
import unittest

from tests.test_charts import run_for, DAY, ENTITY
from tests.test_market import market_fixture
from tianshu.chart_evidence import chart_series, validate_chart_evidence


def chart_evidence_fixture():
    data, ref, permit = market_fixture()
    stock, = data["evidence"]
    bar = stock["bar"]
    bar["payload"].update(lower_limit=90, upper_limit=110)
    shared = {k: bar["payload"][k] for k in ("entity_id", "batch_id", "trade_date", "known_at", "upstream")}
    stock["book"] = bar | dict(source_time="2020-01-02T14:56:00+08:00", payload=dict(
        shared, evidence_ref="private-five", price_basis="unadjusted", currency="CNY",
        volume_unit="share", trade_status="traded",
        bids=[dict(price=101-i, volume=1000) for i in range(5)],
        asks=[dict(price=103+i, volume=500) for i in range(5)]))
    stock["adjustment"] = bar | dict(payload=dict(
        shared, evidence_ref="private-factor", method="cumulative_ratio", factor=1, base_date="2020-01-02",
        previous_trade_date="2019-12-31", covered_through="2020-01-02", action="none", reference_close_cny=100))
    return data, ref, permit


def _validate(stock, prior=100):
    close = datetime.fromisoformat(stock["trade_date"] + "T15:00:00+08:00")
    known = datetime.fromisoformat(stock["known_at"])
    return validate_chart_evidence(stock, close, known, known, False, prior=prior,
                                   bar=stock.get("bar", {}).get("payload"))


def adjusted_history():
    runs = []
    for offset, (price, prior) in enumerate(((10, 10), (5, 5), (6, 5), (5, 6), (6, 5))):
        run = run_for(offset, price)
        row, = run["rows"]
        row.update(prior=str(prior), sector="合成行业", status="eligible", pct="0.00")
        day = run["trade_date"]
        previous = (DAY + timedelta(days=offset - 1 if offset else -3)).date().isoformat()
        shared = dict(entity_id=ENTITY, trade_date=day, batch_id=day, known_at=run["as_of"])
        payload = dict(shared, upstream="private-upstream", evidence_ref="private-record",
                       method="cumulative_ratio", factor=2 if offset else 1, base_date="2026-07-06",
                       previous_trade_date=previous, covered_through=day,
                       reference_close_cny=prior, action="split" if offset == 1 else "none")
        packet = dict(schema_version=0, source="合成权益", entity_id=ENTITY, quality="available",
                      source_time=row["source_time"], received_time=run["as_of"], payload=payload)
        row.update(_validate(shared | {"adjustment": packet}, prior))
        runs.append(run)
    return runs


class ChartEvidenceTests(unittest.TestCase):
    def test_book_requires_ten_consistent_observed_levels(self):
        data, _, _ = chart_evidence_fixture()
        stock, = data["evidence"]
        book = _validate(stock)["book"]
        self.assertEqual(book["bids"][0], {"price": "101", "volume": 1000})
        self.assertEqual(len(book["asks"]), 5)
        self.assertNotIn("private-", json.dumps(book))
        for side, index, field, value in (("bids", 0, "price", 103), ("asks", 4, "price", 111),
                                          ("bids", 2, "price", 100), ("asks", 3, "volume", 0)):
            changed = deepcopy(stock)
            changed["book"]["payload"][side][index][field] = value
            with self.subTest(side=side, field=field), self.assertRaises(ValueError):
                _validate(changed)
        stock["book"]["payload"]["asks"].pop()
        with self.assertRaises(ValueError):
            _validate(stock)

    def test_packet_binding_and_time_limits(self):
        data, _, _ = chart_evidence_fixture()
        stock, = data["evidence"]
        for field, patch in (("book", {"source_time": "2020-01-02T12:00:00+08:00"}),
                             ("book", {"entity_id": ENTITY}),
                             ("book", {"quality": "stale"}),
                             ("adjustment", {"source_time": "2020-01-02T14:00:00+08:00"})):
            with self.subTest(field=field), self.assertRaises(ValueError):
                _validate(stock | {field: stock[field] | patch})
        for change in ({"covered_through": "2020-01-03"}, {"base_date": "2020-01-03"},
                       {"factor": 0}, {"reference_close_cny": 99}, {"batch_id": "other"},
                       {"known_at": "2020-01-02T15:09:00+08:00"}):
            changed = deepcopy(stock)
            changed["adjustment"]["payload"].update(change)
            with self.subTest(change=change), self.assertRaises(ValueError):
                _validate(changed)

    def test_adjust_before_aggregation_and_preserve_raw_inputs(self):
        runs = adjusted_history()
        before = deepcopy(runs)
        for basis, expected in (("forward", [5, 7, 4, 6]), ("backward", [10, 14, 8, 12])):
            view = chart_series(runs[::-1], runs[-1], ENTITY, "week", basis)
            point, = view["points"]
            fields = ("open", "high", "low", "close")
            self.assertEqual([Decimal(point[k]) for k in fields], expected)
            self.assertEqual([Decimal(point["raw_" + k]) for k in fields], [10, 11, 4, 6])
            self.assertEqual((point["amount"], point["volume"]), ("50000.060", "5000"))
            self.assertNotIn("private-", json.dumps(view))
        self.assertEqual(runs, before)
        daily = chart_series(runs, runs[-1], ENTITY, "day", "forward")
        self.assertEqual(Decimal(daily["points"][-1]["ma5"]), Decimal("5.4"))
        self.assertIsNone(daily["points"][-2]["volume_ma5"])
        self.assertEqual(daily["points"][-1]["amount_ma5"], "10000.012")
        self.assertEqual(daily["points"][-1]["volume_ma5"], "1000")
        earlier = chart_series(runs, runs[0], ENTITY, "day", "forward")
        self.assertEqual(earlier["points"][0]["close"], "10")
        self.assertEqual(len(earlier["adjustments"]), 1)

    def test_rename_breaks_price_markers_and_factor_basis_even_after_name_returns(self):
        runs = adjusted_history()
        for run, name in zip(runs, ("合成甲", "合成乙", "合成乙", "合成甲", "合成甲")):
            run["rows"][0]["name"] = name
        old = runs[2]
        old["rows"][0]["announcement_evidence"] = {"events": [
            dict(published_at=old["as_of"], known_at=old["as_of"], title="仅旧名公告")]}
        frozen = deepcopy(runs)
        for basis in ("unadjusted", "forward", "backward"):
            view = chart_series(runs[::-1], runs[-1], ENTITY, "day", basis)
            self.assertEqual([p["close"] for p in view["points"]], ["5", "6"])
            self.assertIsNone(view["points"][-1]["ma5"])
            self.assertEqual([f["trade_date"] for f in view["adjustments"]], [r["trade_date"] for r in runs[3:]])
            self.assertNotIn("仅旧名公告", json.dumps(view, ensure_ascii=False))
            self.assertTrue(any("身份延续待核" in note for note in view["notes"]))
            week, = chart_series(runs, runs[-1], ENTITY, "week", basis)["points"]
            self.assertEqual((week["count"], week["complete"], week["volume"]), (2, False, "2000"))
        earlier = chart_series(runs, old, ENTITY, "day")
        self.assertEqual(earlier["markers"][-1]["title"], "仅旧名公告")
        self.assertEqual(runs, frozen)

    def test_gap_or_future_factor_never_silently_falls_back(self):
        for change in ({"factor": "3"}, {"series": "other"}, {"action": "none"},
                       {"known_at": "2026-07-07T17:00:00+08:00"}):
            runs = adjusted_history()
            runs[1]["rows"][0]["adjustment"].update(change)
            refused = chart_series(runs, runs[-1], ENTITY, "month", "forward")
            self.assertFalse(refused["available"])
            self.assertEqual(refused["points"], [])
            self.assertTrue(refused["notes"])
            self.assertNotIn("17:00:00", json.dumps(refused))
        del runs[1]
        self.assertFalse(chart_series(runs, runs[-1], ENTITY, "year", "backward")["available"])
        runs[0]["rows"][0].pop("adjustment")
        self.assertTrue(chart_series(runs, runs[-1], ENTITY, "day")["available"])

    def test_only_frozen_signal_and_known_announcements_are_marked(self):
        run = adjusted_history()[0]
        stock, = run["rows"]
        stock.update(status="blocked", original_status="eligible")
        event = dict(published_at=run["as_of"], known_at=run["as_of"], title="合成公告")
        stock["announcement_evidence"] = {"events": [event, event | {
            "known_at": "2026-07-07T15:00:00+08:00", "title": "未来更正"}]}
        run["context"] = dict(membership_at=run["as_of"], known_at=run["as_of"],
                              indexes=[dict(name="合成指数", pct="+1.00")])
        run["market_view"] = dict(sectors=[dict(name=stock["sector"], members=[ENTITY],
                                                   count=1, size=10, mean_pct="0.00")])
        view = chart_series([run], run, ENTITY, "day")
        self.assertEqual([m["title"] for m in view["markers"]], ["原判入选", "合成公告"])
        self.assertEqual(view["comparison"]["indexes"][0]["pct"], "+1.00")
        self.assertEqual(view["comparison"]["count"], 1)
        self.assertEqual(view["comparison"]["size"], 10)
        self.assertIsNone(view["book"])
