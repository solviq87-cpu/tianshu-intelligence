"""Constructed view inputs only. No real positions, source imports or gateway."""

from copy import deepcopy
from datetime import datetime, timezone
import json
from unittest import TestCase

from tianshu.holding_session import holding_view
from tianshu.session import market_phase


DAY = "2026-07-07"
YESTERDAY = "2026-07-06T15:10:00+08:00"


def stamp(clock):
    return DAY + "T" + clock + "+08:00"


def example(clock="10:00:00", trade="09:59:58"):
    now = datetime.fromisoformat(stamp(clock))
    items, readings = [], []
    for i, price in enumerate(("10.50", "30.00")):
        identity = dict(entity_id=f"SH:stock:60999{i}", name=f"样本证券{i}")
        pos = dict(status="held", quantity=100, cost="10", sellable=0 if not i else 50,
                   effective_at=stamp("09:00:00"), known_at=stamp("09:01:00"),
                   recorded_at="2026-07-07T01:05:00.000000+00:00")
        items.append(dict(identity, mode="daily", trade_date="2026-07-06", signal_id=f"daily{i}",
                          status="observe", hold=None, expired=True, price="11", source_time=YESTERDAY,
                          market_value="1100", pnl="100", pnl_pct="10.00", weight_pct="50.00",
                          position=pos, watch=None))
        readings.append(dict(identity, source="本地行情", kind="trade", status="观察", price=price,
                             source_time=stamp(trade), received_time=stamp(clock), valid_until=stamp("11:00:00"),
                             fresh=True, timely=True, reasons=[], position={"sellable": 1000}))
    session = dict(mode="intraday", trade_date=DAY, as_of=stamp(clock), checked_at=stamp(clock),
                   rows=readings, phase=market_phase(now), time_proof={"valid": True})
    return items, session, now


class HoldingSessionTests(TestCase):
    def test_session_and_declaration_share_one_live_price_without_changing_the_close(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from tianshu.archive import save, backup
        from tianshu.session_store import ingest_session
        from tianshu.tracking import save_tracking, public_tracking
        from tests.test_tracking import sample, tracking_fixture
        from tests.test_session import A
        from tests.test_session_proof import proof_fixture
        snapshot, permit, now = proof_fixture()
        run = sample(code=A[-6:], price=100)
        run["rows"][0]["name"] = permit["master"]["securities"][A]["name"]
        with TemporaryDirectory() as folder:
            db = Path(folder) / "trial.sqlite"
            prior = datetime.fromisoformat(run["as_of"])
            save(db, run, prior)
            save_tracking(db, tracking_fixture(run), prior)
            original = public_tracking(db, now, False)
            self.assertFalse(original["intraday"]["complete"])
            ingest_session(db, snapshot, permit, now)
            restored = db.with_name("copy.sqlite")
            backup(db, restored)
            result = public_tracking(restored, now, False)
            self.assertEqual(result["items"], original["items"])
            live, = result["intraday"]["rows"]
            self.assertEqual((live["source"], live["price"], live["market_value"]), ("unit-quote", "109", "10900"))
            self.assertTrue(live["timely"])
            self.assertIsNone(live["sellable"])
            self.assertNotIn("intraday", public_tracking(db, now, True))

    def test_distinct_view_explicit_sellable_and_no_mutation(self):
        items, session, now = example()
        items[1].update(hold="block", status="blocked")
        session["rows"][1]["reasons"] = ["跌停，成交能力未确认", "private-detail"]
        before = deepcopy((items, session))
        view = holding_view(items, session, now.astimezone(timezone.utc))
        self.assertEqual(before, (items, session))
        self.assertTrue(view["complete"])
        self.assertEqual((view["market_value"], view["pnl"], view["timely_count"]), ("4050.00", "2050.00", 2))
        a, b = view["rows"]
        self.assertEqual((a["price"], a["pnl"], a["pnl_pct"], a["weight_pct"]), ("10.50", "50.00", "5.00", "25.93"))
        self.assertEqual((a["sellable"], b["sellable"], b["weight_pct"]), (0, 50, "74.07"))
        self.assertIn("关联事件风险拦截", b["risks"])
        self.assertIn("跌停，成交能力未确认", b["risks"])
        self.assertNotIn("private-detail", json.dumps(view, ensure_ascii=False))
        self.assertNotIn("position", a)

    def test_declaration_date_cost_and_timeliness_are_independent(self):
        items, session, now = example()
        items[0]["position"].update(effective_at=YESTERDAY, known_at=YESTERDAY, recorded_at=YESTERDAY)
        items[1]["position"].update(cost=None, sellable=None)
        session.pop("time_proof")
        view = holding_view(items, session, now)
        self.assertTrue(view["complete"])
        self.assertIsNone(view["pnl"])
        self.assertEqual(view["timely_count"], 0)
        for r in view["rows"]:
            self.assertIsNone(r["sellable"])
            self.assertIn("时效未核", r["status"])
            self.assertIsNotNone(r["weight_pct"])
        self.assertIn("跨日", view["rows"][0]["sellable_status"])
        session["time_proof"] = {"valid": True}
        session["rows"][0].update(fresh=False, timely=False, source_time=stamp("09:59:30"))
        view = holding_view(items, session, now)
        self.assertEqual(view["timely_count"], 1)
        self.assertIn("基础观察", view["rows"][0]["status"])
        self.assertEqual(view["market_value"], "4050.00")

    def test_missing_denominator_no_mixed_close_no_paper_or_closed_positions(self):
        items, session, now = example()
        items += [items[0] | dict(mode=m) for m in ("historical", "synthetic")]
        items += [items[0] | dict(position=pos) for pos in (None, {"status": "closed", "quantity": 0})]
        self.assertEqual(holding_view(items, session, now)["total"], 2)
        self.assertEqual(holding_view(items[2:], session, now)["total"], 0)
        for change in (dict(quantity=None), dict(status="unknown")):
            altered = deepcopy(items)
            altered[1]["position"].update(change)
            view = holding_view(altered, session, now)
            self.assertFalse(view["complete"])
            self.assertEqual((view["valued"], view["market_value"], view["pnl"]), (1, None, None))
            self.assertIsNone(view["rows"][0]["weight_pct"])
        session["rows"].pop()
        view = holding_view(items, session, now)
        self.assertIsNone(view["rows"][1]["price"])
        self.assertEqual(view["rows"][0]["market_value"], "1050.00")
        self.assertTrue(all(row["weight_pct"] is None for row in view["rows"]))

    def test_only_current_received_consistent_observations_can_price(self):
        items, session, now = example()
        for change in (dict(status="过期"), dict(status="冲突"), dict(status="暂停"), dict(status="风险拦截"),
                       dict(source="synthetic"), dict(name="不同名称"), dict(entity_id="SZ:stock:009990"),
                       dict(valid_until=stamp("10:00:00")), dict(received_time=stamp("10:00:01")),
                       dict(received_time=stamp("09:59:57")), dict(received_time=None),
                       dict(source_time=YESTERDAY), dict(price="NaN"), dict(price=False), dict(kind="indicative"),
                       dict(kind="matched"), dict(kind="close")):
            altered = deepcopy(session)
            altered["rows"][0].update(change)
            with self.subTest(change=change):
                view = holding_view(items, altered, now)
                self.assertIsNone(view["rows"][0]["market_value"])
                self.assertIsNone(view["rows"][1]["weight_pct"])
        for source in (None, {"unavailable": "时钟回拨"}, session | {"mode": "historical"},
                       session | {"mode": "synthetic"}, session | {"trade_date": "2026-07-06"},
                       session | {"as_of": stamp("10:01:00")}, session | {"phase": "午休"}):
            self.assertEqual(holding_view(items, source, now)["valued"], 0)
        session["rows"].append(session["rows"][0])
        self.assertEqual(holding_view(items, session, now)["valued"], 1)

    def test_actual_match_after_declaration_only(self):
        items, session, now = example("09:25:03", "09:25:01")
        session["rows"][0]["kind"] = "matched"
        view = holding_view(items, session, now)
        self.assertEqual(view["valued"], 1)
        self.assertEqual(view["rows"][0]["kind"], "matched")
        items[0]["position"].update(recorded_at=stamp("09:25:02"))
        current = holding_view(items, session, now)["rows"][0]
        self.assertIn("申报时点", current["status"])
        self.assertIsNone(current["sellable"])
        self.assertIsNone(current["price"])
