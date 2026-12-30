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
    def test_disclosed_action_pauses_portfolio_totals_without_hiding_the_quote_or_risks(self):
        items, session, now = example()
        items[0]["position"]["basis_change"] = "2026-07-06"
        items[0]["hold"] = "block"
        view = holding_view(items, session, now)
        first, other = view["rows"]
        self.assertEqual((view["valued"], view["complete"], view["market_value"]), (1, False, None))
        self.assertEqual((first["price"], first["sellable"], first["market_value"], first["pnl"]),
                         ("10.50", None, None, None))
        self.assertIn("关联事件风险拦截", first["risks"])
        self.assertIn("暂停估值", first["status"])
        self.assertEqual((other["market_value"], other["weight_pct"]), ("3000.00", None))

    def test_verified_block_and_withdrawals_reach_holdings_without_changing_valuation(self):
        from pathlib import Path
        from shutil import copyfile
        from tempfile import TemporaryDirectory
        from tests.test_session_signals import A, confirmed, history, repeat, tick
        from tests.test_tracking import tracking_fixture
        from tianshu.archive import list_runs
        from tianshu.session_store import ingest_session, public_session
        from tianshu.tracking import save_tracking, public_tracking

        folder = Path(self.enterContext(TemporaryDirectory()))
        base = folder / "original.sqlite"
        history(base)
        original = list_runs(base, datetime.fromisoformat(stamp("09:00:00")))[0]
        save_tracking(base, tracking_fixture(original), datetime.fromisoformat(original["as_of"]))
        for case, warning in (("score", "盘中筛选风险拦截"), ("veto", "盘中信号因风险撤回"),
                              ("price", "盘中信号已撤回")):
            with self.subTest(case=case):
                db = folder / (case + ".sqlite")
                copyfile(base, db)
                data, grant, now = confirmed()
                if case == "score":
                    data["screen"]["payload"]["confirmation"]["securities"][A]["riskScore"] = 85
                ingest_session(db, data, grant, now)
                row, = public_tracking(db, now, False)["intraday"]["rows"]
                self.assertEqual(warning in row["risks"], case == "score")
                if case == "price":
                    updated, later = tick(data, "10:00:01", 10)
                else:
                    updated, later = repeat(data, "10:00:01")
                    p = updated["screen"]["payload"]
                    if case == "score":
                        p.pop("confirmation")  # Missing evidence cannot lift the previous hard stop.
                    else:
                        p["confirmation"]["market_risk"]["blocked"] = True
                ingest_session(db, updated, grant, later)
                quote = public_session(db, later, False)["rows"][0]
                self.assertFalse(quote["formal"])
                result = public_tracking(db, later, False)["intraday"]
                item, = result["rows"]
                self.assertEqual(item["risks"].count(warning), 1)
                self.assertEqual(item["price"], quote["price"])
                self.assertEqual(result["market_value"], "1000" if case == "price" else "1040.0")
                self.assertIsNone(item["sellable"])
                self.assertNotIn("private-", json.dumps(result))

    def test_veto_reaches_unranked_or_unpriced_holdings(self):
        from pathlib import Path
        from shutil import copyfile
        from tempfile import TemporaryDirectory
        from tests.test_session_signals import A, confirmed, history
        from tests.test_tracking import tracking_fixture
        from tianshu.archive import list_runs
        from tianshu.session_store import ingest_session, public_session
        from tianshu.tracking import save_tracking, public_tracking

        folder = Path(self.enterContext(TemporaryDirectory()))
        base = folder / "history.sqlite"
        history(base)
        original = list_runs(base, datetime.fromisoformat(stamp("09:00:00")))[0]
        for case in ("unranked", "quantity"):
            with self.subTest(case=case):
                db = folder / (case + ".sqlite")
                copyfile(base, db)
                declaration = tracking_fixture(original)
                data, grant, now = confirmed()
                p = data["screen"]["payload"]
                if case == "unranked":
                    p["confirmation"]["market_risk"]["blocked"] = True
                    p["quotes"]["items"][0]["speed_pct"] = -1
                else:
                    p["confirmation"]["securities"][A]["riskScore"] = 85
                    declaration["position"].update(quantity=None, sellable=None)
                save_tracking(db, declaration, datetime.fromisoformat(original["as_of"]))
                ingest_session(db, data, grant, now)
                quote = public_session(db, now, False)["rows"][0]
                result = public_tracking(db, now, False)["intraday"]
                row, = result["rows"]
                if case == "unranked":
                    self.assertNotIn("screens", quote)
                    self.assertIn("涨速为负", quote["prefilters"][0]["reasons"])
                    self.assertEqual(row["risks"].count("市场硬风险"), 1)
                    self.assertEqual(row["price"], quote["price"])
                else:
                    self.assertIn("盘中筛选风险拦截", row["risks"])
                    self.assertNotIn("个股风险分达到85", row["risks"])
                    self.assertEqual(row["status"], "申报持仓量待核")
                    self.assertFalse(result["complete"])
                    self.assertIsNone(result["market_value"])
                    self.assertIsNone(row["sellable"])
                    self.assertIsNone(row["weight_pct"])

    def test_unranked_stop_requires_same_holding_and_valid_times(self):
        items, session, now = example()
        first, other = session["rows"]
        stop = dict(entity_id=first["entity_id"], trade_date=DAY, source_time=stamp("09:59:58"),
                    known_at=stamp("09:59:57"), checked_at=stamp("09:59:59"),
                    reasons=["板块硬风险", "private-detail", "板块硬风险"])
        first["risk_stop"] = stop
        view = holding_view(items, session, now)
        self.assertEqual(view["rows"][0]["risks"].count("板块硬风险"), 1)
        self.assertNotIn("private-detail", json.dumps(view))
        for change in (dict(entity_id=other["entity_id"]), dict(trade_date="2026-07-06"),
                       dict(source_time=YESTERDAY), dict(known_at=stamp("10:00:01")),
                       dict(known_at=stamp("09:00:00")), dict(checked_at=stamp("09:59:56"))):
            with self.subTest(change=change):
                first["risk_stop"] = stop | change
                self.assertNotIn("板块硬风险", holding_view(items, session, now)["rows"][0]["risks"])

    def test_screen_warning_requires_matching_rank_and_visible_window(self):
        items, session, now = example()
        first, second = session["rows"]
        name = dict(phase=session["phase"], version="r1", name="盘中动量")
        scope = dict(name, captured_at=stamp("09:59:58"), checked_at=stamp("09:59:59"),
                     valid_until=stamp("10:01:00"), order=[first["entity_id"], second["entity_id"]])
        first["screens"] = [dict(name, rank=1, latest_at=scope["captured_at"],
                                 confirmation=dict(status="blocked", reasons=["private-detail"]))]
        session["screens"] = [scope]
        warning = "盘中筛选风险拦截"
        view = holding_view(items, session, now)
        self.assertIn(warning, view["rows"][0]["risks"])
        self.assertNotIn(warning, view["rows"][1]["risks"])
        self.assertNotIn("private-detail", json.dumps(view))
        for patch in (dict(order=scope["order"][::-1]), dict(phase="午休"), dict(version="r2"),
                      dict(valid_until=stamp("10:00:00")), dict(checked_at=stamp("10:00:01")),
                      dict(captured_at=YESTERDAY), dict(order=[])):
            with self.subTest(patch=patch):
                view = holding_view(items, session | {"screens": [scope | patch]}, now)
                self.assertNotIn(warning, view["rows"][0]["risks"])
                self.assertEqual(view["market_value"], "4050.00")

    def test_withdrawal_is_bound_to_the_latest_signal_for_the_same_stock_and_phase(self):
        from tianshu.session_receipt import signal_key
        items, session, now = example()
        first, second = session["rows"]
        phase = session["phase"]
        signal = dict(signal_id=signal_key(DAY, first["entity_id"], phase), phase=phase, version=2,
                      state="已撤回", formal=False, first_at=stamp("09:59:58"),
                      known_at=stamp("09:59:59"), expires_at=stamp("10:00:10"))
        warning = "盘中信号已撤回"
        first["intraday_signals"] = [signal]
        self.assertIn(warning, holding_view(items, session, now)["rows"][0]["risks"])
        for patch in (dict(signal_id=signal_key(DAY, second["entity_id"], phase)), dict(phase="午休"),
                      dict(known_at=stamp("10:00:01")), dict(expires_at=stamp("10:00:00")),
                      dict(first_at=YESTERDAY), dict(first_at=stamp("09:01:00"))):
            with self.subTest(patch=patch):
                first["intraday_signals"] = [signal | patch]
                self.assertNotIn(warning, holding_view(items, session, now)["rows"][0]["risks"])
        first["intraday_signals"] = [signal | dict(version=3, state="有效", formal=True), signal]
        self.assertNotIn(warning, holding_view(items, session, now)["rows"][0]["risks"])
        first.update(name="名称已变", intraday_signals=[signal])
        self.assertNotIn(warning, holding_view(items, session, now)["rows"][0]["risks"])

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
            self.assertIn("实际撮合低于当日适用前收", live["risks"])
            self.assertTrue(live["timely"])
            self.assertIsNone(live["sellable"])
            self.assertNotIn("intraday", public_tracking(db, now, True))

    def test_low_open_needs_same_day_match_after_declaration_not_an_indication(self):
        items, session, now = example()
        first = session["rows"][0]
        first["prior"] = "10"
        match = dict(price="9.90", source="本地行情", source_time=stamp("09:25:00"),
                     received_time=stamp("09:25:02"), valid_until=stamp("09:30:00"))
        warning = "实际撮合低于当日适用前收"
        first["auction"] = dict(matched=match, low_open=True)
        view = holding_view(items, session, now)
        self.assertIn(warning, view["rows"][0]["risks"])
        self.assertNotIn(warning, view["rows"][1]["risks"])
        self.assertEqual(view["rows"][0]["price"], "10.50")
        first["auction"] = dict(indicative=match, low_open=True)
        self.assertNotIn(warning, holding_view(items, session, now)["rows"][0]["risks"])
        for change in (dict(source_time=YESTERDAY), dict(source_time=stamp("09:24:59")),
                       dict(received_time=stamp("10:00:01")), dict(price="10"), dict(source="synthetic")):
            with self.subTest(change=change):
                first["auction"] = dict(matched=match | change, low_open=True)
                self.assertNotIn(warning, holding_view(items, session, now)["rows"][0]["risks"])
        first["auction"] = dict(matched=match, low_open=True)
        items[0]["position"]["recorded_at"] = stamp("09:25:01")
        self.assertNotIn(warning, holding_view(items, session, now)["rows"][0]["risks"])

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
