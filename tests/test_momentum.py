"""Synthetic, isolated intraday receipts. No external data or trading actions."""

from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tianshu.momentum import _tie_break, momentum_prefilter, momentum_projection
from tianshu.pool_archive import _previous
from tianshu.pools import _member


DAY, NAME = "2026-12-29", "盘中动量"


def at(hms):
    return f"{DAY}T{hms}+08:00"


def listed(items):
    return dict(count=len(items), items=items)


def fixture(n=2):
    rows, quotes, stages, histories = [], [], [], {}
    days, day = [], DAY
    for _ in range(59):
        day = _previous(day)
        days.insert(0, day)
    proof = dict(source_time=at("09:59:45"), received_time=at("09:59:46"),
                 evidence_ref="synthetic-funds", method="vendor-order-size-estimate")
    for i in range(n):
        key, name = f"SH:stock:60{i:04d}", f"合成{i}"
        row = dict(entity_id=key, name=name, sector="样本行业", prior="10", signal_id=f"sig{i}",
                   price="10.6", status="observe", reasons=["原观察"], bar={"upper_limit": "11"})
        rows.append(row)
        prior = dict(entity_id=key, at=at("09:50:00"), known_at=at("09:50:00"), ema=None,
                     origin="initial", evidence_ref="synthetic-empty")
        quotes.append(dict(proof, entity_id=key, name=name, sector=row["sector"], price_cny=Decimal("10.4"),
                           reference_close_cny=10, open_cny=10, high_cny=Decimal("10.5"), low_cny=10,
                           volume_shares=20_000_000, seal_shares=0, pct=4, speed_pct=0, turnover_pct=3,
                           amount_cny=200_000_100, float_cap_cny=3_500_000_000, main_net_cny=0,
                           main_pct=0, limit_pct=10, upper_limit_cny=11, prior=prior))
        stages.append(dict(entity_id=key, stage="excluded", known_at=at("09:55:00"), evidence_ref=f"stage{i}"))
        history = []
        for j, d in enumerate(days):
            price, prev = ("9.9", "10") if j % 2 else ("10", "9.9")
            history.append(dict(entity_id=key, trade_date=d, as_of=d+"T15:30:00+08:00", close=price,
                                open=prev, low="9.8", high="10.1", prior=prev, volume=20_000_000))
        # A same-day daily bar cannot influence this scan.
        history.append(dict(trade_date=DAY, as_of=at("15:30:00"), close="10.6"))
        histories[key] = history
    sector = dict(proof, code="B0", name="样本行业", main_net_cny=1_000_000)
    base = dict(mode="synthetic", trade_date=DAY, batch_id="sample")
    run = dict(base, rows=rows, as_of=at("16:00:00"), breadth=dict(universe_size=n, qualified_observed=n))
    data = dict(base, entity_id="CN:market:A", upstream="synthetic-securities", evidence_ref="test-data",
                known_at=at("15:40:00"), current_seals=listed([]), universe_count=n, observed_count=n,
                captured_at=at("10:00:00"), board="all", max_items=20, scan_seals=listed([]),
                stages=listed(stages), candidates=listed([]), sectors=listed([sector]), quotes=listed(quotes))
    packet = dict(schema_version=0, entity_id="CN:market:A", quality="available", source="synthetic",
                  payload=data, source_time=at("15:30:00"), received_time=at("15:31:00"))
    return run, packet, histories


def tied_fixture():
    """Same intraday quote metrics, distinct previous net flows. No supplied scores."""
    run, packet, histories = fixture()
    p = packet["payload"]
    universe = []
    for i, q in enumerate(p["quotes"]["items"]):
        key = q["entity_id"]
        q["float_cap_cny"] = 6000000000
        day, close, bars = DAY, Decimal("10"), []
        for j in range(94):
            day = _previous(day)
            step = 1 if j < 6 else -1 if j == 6 else 0
            old = close - step * Decimal(".05")
            low, high = min(old, close), max(old, close)+Decimal(".05")
            # One quarter of the synthetic shares trades at each OHLC print.
            amount = (old + high + low + close) * 5_000_000
            bars.insert(0, dict(entity_id=key, trade_date=day, as_of=day+"T15:30:00+08:00",
                                open=old, prior=old, low=low, high=high,
                                close=close, volume=20_000_000, amount=amount, limit_pct=10, turnover=6))
            close = old
        histories[key] = bars + histories[key][-1:]
        net = 2000000 if i else -2000000
        funds = [dict(trade_date=d, main_net_cny=net if d != DAY else 0, big_net_cny=0, super_net_cny=0)
                 for d in (bars[-2]["trade_date"], bars[-1]["trade_date"], DAY)]
        universe.append(dict(entity_id=key, listed_on="2020-01-02", funds=funds))
    p.update(stages=None, candidates=dict(raw_scan=dict(
        model_state="cold", known_at=at("09:59:50"), evidence_ref="test-only", universe=listed(universe))))
    return run, packet, histories


def project(run, packet, histories, session=None):
    data, annotations = momentum_projection(run, packet, member=_member, histories=histories, session=session)
    return (*data[NAME], annotations[NAME])


def published(data):
    item = data["stages"]["items"][1]
    item.update(stage="published")
    entry = dict(entity_id=item["entity_id"], evidence_ref=item["evidence_ref"], score=100, profit_pct=100,
                 zt90=5, price_cny=10, quote_at=at("09:54:00"))
    data["candidates"] = listed([entry])
    return entry


class Momentum(TestCase):
    def test_synthetic_raw_scan_freezes_at_ingest_and_is_reused_at_close(self):
        from tests.test_session_selection import close_inputs, screen_fixture, DAY as day, ts
        from tianshu.archive import backup, save
        from tianshu.pipeline import _canonical, _fingerprint, analyze
        from tianshu.session_store import ingest_session, public_session

        def daily(date, bar=None):
            data, ref, _ = close_inputs(date)
            data["mode"] = ref["source"] = "synthetic"
            del ref["quote_origin"], ref["benchmark"]
            for q, stock in zip(data["observations"], data["evidence"]):
                q["source"] = "synthetic"
                raw = stock["bar"]["payload"]
                raw["open"] = 10
                if not bar:
                    continue
                price, prior = bar["close"], bar["prior"]
                q["payload"].update(close_cny_unadjusted=price, reference_close_cny=prior)
                ref["closes"][q["entity_id"]], ref["reference_closes"][q["entity_id"]] = price, prior
                raw.update(close=price, open=prior, high=bar["high"], low=bar["low"], volume=bar["volume"],
                           upper_limit=round(prior*Decimal("1.1"), 2), lower_limit=round(prior*Decimal(".9"), 2))
                stock.update(turnover_pct=bar["turnover"], amount=bar["amount"])
                data["market"]["breadth"]["payload"].update(qualified_flat=2*int(price == prior),
                        qualified_up=2*int(price > prior), qualified_down=2*int(price < prior))
            return data, ref, datetime.fromisoformat(ref["as_of"])

        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = Path(folder.name) / "synthetic.sqlite"
        _, tied, histories = tied_fixture()
        dates = [day]
        for _ in range(94):
            dates.insert(0, _previous(dates[0]))
        for date, bar in zip(dates[:-1], next(iter(histories.values()))):
            data, ref, now = daily(date, bar)
            save(db, analyze(data, ref, now), now)

        snapshot, permit, now = screen_fixture()
        snapshot, permit = json.loads(_canonical([snapshot, permit]).replace("unit-", "synthetic-"), parse_float=Decimal)
        screen = snapshot["screen"]
        p = screen["payload"]
        snapshot["mode"] = permit["mode"] = p["mode"] = "synthetic"
        permit["local_analysis_and_archive"] = False
        source = tied["payload"]["candidates"]["raw_scan"]
        source["known_at"] = ts("09:59:52")
        for q, tick, stock in zip(p["quotes"]["items"], snapshot["observations"], source["universe"]["items"]):
            q.update(float_cap_cny=6000000000, observation_id=_fingerprint(tick))
            stock["entity_id"] = q["entity_id"]
            for f, d in zip(stock["funds"], dates[-3:]):
                f["trade_date"] = d
        p.update(stages=None, candidates=dict(raw_scan=source), max_items=1)
        self.assertTrue(ingest_session(db, snapshot, permit, now, demo=True))
        view = public_session(db, now, True)
        self.assertEqual(view["screens"][0]["order"], [snapshot["observations"][1]["entity_id"]])
        (winner,) = [r["screens"][0] for r in view["rows"] if r.get("screens")]
        self.assertEqual((winner["first_price"], winner["formal"]), ("10.4", False))
        self.assertIn("同分排序值 44", winner["first_reasons"][2])
        data, ref, now = daily(day)
        del p["kind"], p["valid_until"]
        for q in p["quotes"]["items"]:
            del q["observation_id"]
        p.update(current_seals=listed([]), known_at=ref["as_of"])
        screen.update(source_time=ref["as_of"], received_time=ref["as_of"])
        data["market"]["momentum"] = screen
        with patch("tianshu.momentum.momentum_ranking", side_effect=AssertionError):
            save(db, analyze(data, ref, now), now)
        backup(db, db.with_suffix(".backup"))

    def test_resolve_ties_from_same_batch_without_prefilled_candidates_or_close(self):
        run, packet, history = tied_fixture()
        p = packet["payload"]
        p["max_items"] = 1
        before = deepcopy((run, packet, history))
        members, gaps, _ = project(run, packet, history)
        self.assertEqual((run, packet, history), before)
        self.assertEqual((gaps, [m["signal_id"] for m in members]), (0, ["sig1"]))
        self.assertIn("同分排序值 44（同批原始量价资金复算，未收盘", members[0]["reasons"][2])
        self.assertFalse(members[0]["formal"])
        for bars in history.values():
            bars.pop()
        self.assertEqual(project(run, packet, history)[0], members)
        a, b = p["candidates"]["raw_scan"]["universe"]["items"]
        # Both observations need the same verified three-day amount window.
        with patch.dict(history[a["entity_id"]][-2], amount=None):
            self.assertEqual(project(run, packet, history)[:2], ([], 2))
            with patch.dict(a["funds"][-1], main_net_cny=1), self.assertRaisesRegex(ValueError, "当日主力"):
                project(run, packet, history)
        a["funds"], b["funds"] = b["funds"], a["funds"]
        reversed_flow, gaps, _ = project(run, packet, history)
        self.assertEqual((gaps, [m["signal_id"] for m in reversed_flow]), (0, ["sig0"]))
        # A missing original does not prove a neutral observation.
        history[a["entity_id"]].pop(0)
        self.assertEqual(project(run, packet, history)[:2], ([], 2))
        p["quotes"]["items"][1]["speed_pct"] = 1
        self.assertEqual(project(run, packet, history)[1], 0)

    def test_raw_tie_inputs_reject_future_data_mixed_order_and_conflicting_flows(self):
        for bad in ("future", "unreceived", "mixed", "extras", "stages", "basis", "later", "funds", "amount", "stock"):
            run, packet, history = tied_fixture()
            p = packet["payload"]
            raw = p["candidates"]["raw_scan"]
            a, b = raw["universe"]["items"]
            if bad == "future":
                raw["known_at"] = at("10:00:01")
            elif bad == "unreceived":
                raw["known_at"] = at("09:59:45")
            elif bad == "mixed":
                p["candidates"].update(listed([]))
            elif bad == "extras":
                a["score"] = 100
            elif bad == "stages":
                p["stages"] = listed([])
            elif bad == "basis":
                history[a["entity_id"]][0]["price_basis"] = "adjusted"
            elif bad == "later":
                history[a["entity_id"]][0]["as_of"] = at("10:00:01")
            elif bad == "funds":
                a["funds"][-1]["main_net_cny"] = 1
            elif bad == "amount":
                a["funds"][-1]["super_net_cny"] = -p["quotes"]["items"][0]["amount_cny"] - 1
            else:
                a["entity_id"] = b["entity_id"]
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                project(run, packet, history)

    def test_percent_is_scaled_before_clip_and_only_breaks_ties(self):
        self.assertEqual(_tie_break(None, 0, 0, 6, 3), 17)
        self.assertEqual(_tie_break((100, 100, 5), 0, 0, 6, 3), 92)
        self.assertEqual(_tie_break((100, 100, 5), 20, 8, 3, 3), 97)
        self.assertEqual(_tie_break(None, -80, 0, 6, 3), 5)
        run, packet, histories = fixture()
        data = packet["payload"]
        before = deepcopy((run, packet, histories))
        members, gaps, detail = project(run, packet, histories)
        self.assertEqual(before, (run, packet, histories))
        self.assertEqual((gaps, detail["candidate_count"]), (0, 2))
        self.assertEqual([r["signal_id"] for r in members], ["sig0", "sig1"])
        self.assertIn("原分 35，共享平滑后 35，同分排序值 17", members[0]["reasons"][2])
        published(data)
        self.assertEqual(project(run, packet, histories)[0][0]["signal_id"], "sig1")
        data["quotes"]["items"][0]["prior"].update(origin="auction", ema=70)
        self.assertEqual(project(run, packet, histories)[0][0]["signal_id"], "sig0")
        run["rows"][0].update(status="blocked", reasons=["既有风险"])
        data["max_items"] = 1
        members, gaps, detail = project(run, packet, histories)
        self.assertEqual((members, gaps), ([], 0))
        self.assertFalse(detail["inactive"][0]["formal"])
        self.assertIn("既有风险", detail["inactive"][0]["reasons"])

    def test_independent_sort_requires_publication_only_when_ties_matter(self):
        run, packet, histories = fixture(3)
        data = packet["payload"]
        data.update(stages=None, candidates=None, max_items=1)
        # A tie at the cut cannot be resolved by inventing neutral features.
        members, gaps, detail = project(run, packet, histories)
        self.assertEqual((members, gaps), ([], 3))
        self.assertIn("并列", detail["reason"])
        quotes = data["quotes"]["items"]
        quotes[2]["speed_pct"] = 1
        members, gaps, _ = project(run, packet, histories)
        self.assertEqual(([m["signal_id"] for m in members], gaps), (["sig2"], 0))
        self.assertIn("未用候选同分项", members[0]["reasons"][2])
        data["max_items"] = 3
        self.assertEqual(project(run, packet, histories)[:2], ([], 3))
        quotes[1]["speed_pct"] = 2
        members, gaps, _ = project(run, packet, histories)
        self.assertEqual(([m["signal_id"] for m in members], gaps), (["sig1", "sig2", "sig0"], 0))
        run["rows"][1].update(status="blocked", reasons=["既有风险"])
        data["max_items"] = 1
        self.assertEqual(project(run, packet, histories)[:2], ([], 0))

    def test_caps_boards_and_measured_inputs(self):
        run, packet, h = fixture(1)
        q = packet["payload"]["quotes"]["items"][0]
        self.assertTrue(momentum_prefilter(q | dict(pct=2, turnover_pct=15, amount_cny=200_000_000), "main", 35)["hit"])
        self.assertTrue(momentum_prefilter(q | dict(entity_id="SZ:stock:309999"), "gem", 35)["hit"])
        for patch in (dict(pct=8), dict(speed_pct=-1), dict(turnover_pct=1), dict(turnover_pct=16),
                      dict(amount_cny=199999999), dict(name="*ST样本"), dict(name="XR *ＳＴ 样本"),
                      dict(entity_id="SH:stock:689999")):
            self.assertFalse(momentum_prefilter(q | patch, "all", 35)["hit"])
        q["float_cap_cny"] = 3_490_000_000
        members, gaps, details = project(run, packet, h)
        self.assertEqual((members, gaps), ([], 0))
        self.assertFalse(details["prefilter"][0]["hit"])
        q["float_cap_cny"] = None
        self.assertEqual(project(run, packet, h)[:2], ([], 1))

    def test_reject_stale_time_travel_and_mismatched_session(self):
        run, packet, histories = fixture(1)
        data = packet["payload"]
        q = data["quotes"]["items"][0]
        for change in (dict(captured_at=at("12:30:00")), dict(captured_at=at("15:00:00")),
                       dict(scan_seals=listed([q["entity_id"]])), dict(max_items=51), dict(board="other")):
            with self.assertRaises(ValueError):
                project(run, packet | dict(payload=data | change), histories)
        for patch in (dict(source_time=at("09:59:44")), dict(method="unknown"), dict(speed_pct=None),
                      dict(prior=None), dict(main_pct=None)):
            altered = data | dict(quotes=listed([q | patch]))
            self.assertEqual(project(run, packet | dict(payload=altered), histories)[:2], ([], 1))
        for patch in (dict(pct=7), dict(received_time=at("10:00:01")), dict(rank=2), dict(amount_cny=1)):
            altered = data | dict(quotes=listed([q | patch]))
            with self.assertRaises(ValueError):
                project(run, packet | dict(payload=altered), histories)
        reading = run["rows"][0] | dict(kind="trade", source_time=q["source_time"])
        with self.assertRaises(ValueError):
            project(run, packet, histories, run | dict(rows=[reading]))
        reading["price"] = "10.4"
        self.assertEqual(len(project(run, packet, histories, run | dict(rows=[reading]))[0]), 1)

    def test_only_intraday_capture_can_change_the_technical_adjustment(self):
        run, packet, h = fixture(1)
        original = project(run, packet, h)
        row = run["rows"][0]
        series = h[row["entity_id"]]
        row.update(price="11")
        series[-1].update(close="11", volume=10)
        packet["payload"]["current_seals"] = listed([row["entity_id"]])
        self.assertEqual(original, project(run, packet, h))
        series.pop()
        self.assertEqual(original, project(run, packet, h))
        series[0]["as_of"] = at("10:30:00")
        with self.assertRaises(ValueError):
            project(run, packet, h)
        series.pop(0)
        self.assertEqual(project(run, packet, h)[:2], ([], 1))

    def test_missing_publication_is_not_an_empty_or_neutral_candidate_record(self):
        run, packet, histories = fixture()
        data = packet["payload"]
        self.assertEqual(momentum_projection(run, None, member=_member), ({}, {}))
        for patch in (dict(stages=None), dict(candidates=None), dict(quotes=listed([])), dict(scan_seals=None)):
            self.assertEqual(project(run, packet | dict(payload=data | patch), histories)[:2], ([], 2))
        entry = published(data)
        entry["profit_pct"] = None
        self.assertEqual(project(run, packet, histories)[:2], ([], 2))
        entry["profit_pct"] = 88
        data["stages"]["items"][1]["known_at"] = at("15:05:00")
        with self.assertRaises(ValueError):
            project(run, packet, histories)

    def test_sector_funds_boundary_is_not_a_manual_rank(self):
        run, packet, histories = fixture(1)
        data = packet["payload"]
        origin = data["sectors"]["items"][0]
        others = [origin | dict(code=f"B{i+1}", name=f"其他{i}", main_net_cny=1_000_024-i) for i in range(25)]
        data["sectors"] = listed([origin, *others])
        self.assertEqual(project(run, packet, histories)[:2], ([], 1))
        origin["main_net_cny"] = 0
        self.assertIn("非资金前二十五", project(run, packet, histories)[0][0]["reasons"][1])
