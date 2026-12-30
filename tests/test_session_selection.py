"""Synthetic timelines on a virtual clock. No market, application or account is contacted."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_auction import example
from tests.test_events import event_fixture, revision
from tests.test_momentum import DAY as ORIGINAL_DAY, fixture
from tests.test_pool_input import record
from tests.test_session import A, B, BATCH, DAY, packet, ts
from tests.test_session_proof import proof_fixture
from tianshu.archive import backup, list_runs, save
from tianshu.events import ingest_events
from tianshu.pipeline import _canonical, _fingerprint, analyze
from tianshu.pool_archive import _bar_source, _previous
from tianshu.review import public_reviews
from tianshu.session import market_phase
from tianshu.session_store import ingest_session, public_session, session_scope
from tianshu.web import public_runs


def close_inputs(day=DAY):
    data, ref, permit = json.loads(_canonical(list(record(day))).replace("SZ:stock:990099", A)
                                   .replace("test-only", BATCH), parse_float=Decimal)
    data["mode"] = permit["mode"] = "daily"
    evidence = data["evidence"][0]
    evidence.update(name="合成0", sector="样本行业", amount=300_000_000)
    evidence["bar"]["payload"].update(volume=30_000_000, open=Decimal("10.2"))
    master = permit["master"]["securities"]
    master[A].update(name=evidence["name"], sector=evidence["sector"])
    other, stock = json.loads(_canonical([data["observations"][0], evidence]).replace(A, B),
                              parse_float=Decimal)
    stock.update(name="合成1")
    stock["bar"]["payload"]["open"] = 10
    master[B] = dict(master[A], name=stock["name"])
    data["observations"].append(other)
    data["evidence"].append(stock)
    ref["closes"][B] = ref["reference_closes"][B] = 10
    data["market"]["breadth"]["payload"].update(universe_size=2, qualified_observed=2, qualified_flat=2)
    return data, ref, permit


def save_close(db, day=DAY, move=0):
    data, ref, permit = close_inputs(day)
    if move:
        prior, price = (Decimal("9.9"), 10) if move > 0 else (10, Decimal("9.9"))
        data["market"]["breadth"]["payload"].update(qualified_flat=0, qualified_up=2*int(move>0),
                                                    qualified_down=2*int(move<0))
        for q, stock in zip(data["observations"], data["evidence"]):
            key = q["entity_id"]
            q["payload"].update(close_cny_unadjusted=price, reference_close_cny=prior)
            ref["closes"][key], ref["reference_closes"][key] = price, prior
            stock["bar"]["payload"].update(close=price, upper_limit=prior*Decimal("1.1"),
                                           lower_limit=prior*Decimal(".9"), high=Decimal("10.8"))
    now = datetime.fromisoformat(ref["as_of"])
    save(db, analyze(data, ref, now, permit), now)
    return now


def history(db):
    days = [_previous(DAY)]
    for _ in range(58):
        days.insert(0, _previous(days[0]))
    for day in days:
        save_close(db, day, {days[-4]: -1, days[-3]: 1}.get(day, 0))


def screen_fixture(opening=False):
    snapshot, grant, now = proof_fixture()
    stamp = ts("09:26:00" if opening else "10:00:00")
    now = datetime.fromisoformat(stamp)
    grant["calendar"]["phase"] = market_phase(now)
    grant["market_roster"]["entities"] = [A, B]
    grant["master"]["securities"] = {k: dict(name="合成" + str(i), sector="样本行业", is_st=False,
        reference_close_cny=10, limit_up_cny=11, limit_down_cny=9, trade_status="active", tradable=True)
        for i, k in enumerate((A, B))}
    snapshot.update(as_of=stamp, observations=[], suspected=[])
    if opening:
        snapshot["clock_samples"][0].update(evidence_ref="private-open-clock", local_time=ts("09:25:00"), reference_time=ts("09:25:00"),
                                            known_at=ts("09:25:01"))
    original = (example() if opening else fixture())[1]
    screen = json.loads(_canonical(original).replace("SH:stock:600000", A).replace("SH:stock:600001", B)
                        .replace(ORIGINAL_DAY, DAY), parse_float=Decimal)
    screen.update(source="unit-quote", source_time=stamp, received_time=stamp)
    p = screen["payload"]
    p.pop("current_seals")
    p.update(upstream="unit-origin", batch_id=BATCH, kind="opening" if opening else "momentum",
             mode="intraday", captured_at=stamp, known_at=stamp, valid_until=ts("09:30:00" if opening else "10:02:00"))
    if opening:
        p.pop("sectors")
        p.pop("source_order")
        p["prior_seals"]["trade_date"] = _previous(DAY)
    else:
        p["sectors"]["items"][0].update(source_time=ts("09:59:50"), received_time=ts("09:59:51"))
    for i, item in enumerate(p["opening" if opening else "quotes"]["items"]):
        if opening:
            tick = packet(item["entity_id"], "09:25:50", "matched", 10 if i else Decimal("10.2"),
                          receipt="09:25:51", end="09:30:00")
        else:
            tick = packet(item["entity_id"], "09:59:50", "trade", item["price_cny"], receipt="09:59:51")
            item.update(source_time=tick["source_time"], received_time=tick["received_time"])
        tick["source"], tick["payload"]["upstream"] = "unit-quote", "unit-origin"
        tick["payload"]["reference_close_cny"] = 10
        snapshot["observations"].append(tick)
        item["observation_id"] = _fingerprint(tick)
    snapshot["screen"] = screen
    return snapshot, grant, now


class SelectionTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "screens.sqlite"

    def test_research_uses_original_open_and_late_tape_not_a_relabelled_close(self):
        from tests.test_pool_input import research_packet
        from tianshu.pool_archive import public_pools
        from tianshu.research_rules import RESEARCH_FIELDS

        def replay(case):
            db = self.db.with_name(case + ".sqlite")
            data, ref, permit = close_inputs()
            now = datetime.fromisoformat(ref["as_of"])
            stock = data["evidence"][0]
            stock["research"] = []
            fields = dict(auction_final=True, auction_return_pct=2, prior_limit_streak=1,
                          prior_weak_close=True, open_support_confirmed=True,
                          auction_turnover_ratio=Decimal("0.05"))
            for key, value in fields.items():
                p = research_packet(stock, key, value, RESEARCH_FIELDS[key])
                when = "15:07:45" if case == "after-close" else "09:25:51"
                observed = "15:07:45" if case == "after-close" else "09:25:50"
                p.update(source_time=ts(observed), received_time=ts(when))
                p["payload"].update(known_at=ts(when), observed_at=ts(observed), recorded_at=ts(when))
                if key == "auction_turnover_ratio":
                    if case == "missing":
                        continue
                    if case == "delayed":
                        p["payload"]["recorded_at"] = ts("09:26:00.001")
                    if case == "below":
                        p["payload"]["value"] = Decimal("0.04999")
                stock["research"].append(p)
            if case == "after-close":
                data["observations"][0]["payload"]["close_cny_unadjusted"] = ref["closes"][A] = 11
                data["market"]["breadth"]["payload"].update(qualified_up=1, qualified_flat=1)
                for key, value in (("minutes_to_close", 8), ("close_location", 1), ("daily_return_pct", 10)):
                    p = research_packet(stock, key, value, RESEARCH_FIELDS[key])
                    p["source_time"] = p["payload"]["observed_at"] = ts("15:07:45")
                    stock["research"].append(p)
                del stock["bar"]
            elif case != "no-tape":
                snapshot, grant, start = screen_fixture(True)
                del snapshot["screen"]
                ingest_session(db, snapshot, grant, start)
                source = {"early": "14:44:59.999", "stale": "14:51:59", "indicative": "14:57:01"}.get(
                    case, "14:52:00")
                read = {"early": "14:45:01", "stale": "14:52:14", "indicative": "14:57:02"}.get(
                    case, "14:52:06")
                checked = datetime.fromisoformat(ts(read))
                snapshot["as_of"] = ts(read)
                grant["calendar"]["phase"] = market_phase(checked)
                snapshot["clock_samples"].append(snapshot["clock_samples"][0] | dict(
                    local_time=ts("14:44:10"), reference_time=ts("14:44:10.001"), known_at=ts("14:44:11"),
                    valid_until=ts("15:10:00"), evidence_ref="private-late-clock"))
                price = Decimal("10.29" if case == "position" else "10.30")
                tick = packet(A, source, "indicative" if case == "indicative" else "trade", price, receipt=read)
                tick["source"] = "unit-quote"
                tick["payload"].update(reference_close_cny=10, upstream="unit-origin")
                if case not in ("indicative", "bare"):
                    tick["payload"]["trade_detail"] = dict(name="合成0", volume=100_000, volume_unit="share",
                        amount=1_020_000, amount_unit="CNY", high_cny=Decimal("10.4"), low_cny=Decimal("9.9"))
                snapshot["observations"].append(tick)
                ingest_session(db, snapshot, grant, checked)
            run = analyze(data, ref, now, permit)
            save(db, run, now)
            row = run["rows"][0]
            notes = public_pools(db, now, False, row["signal_id"], row["snapshot_id"])["rows"][0]
            return row["status"], {r["name"]: r for r in notes["patterns"] if r["group"] == "研究"}

        before, rules = replay("valid")
        for name in ("一进二", "竞价确认", "弱转强", "尾盘确认"):
            self.assertTrue(rules[name]["hit"], rules[name])
            self.assertIn("14:52:00" if name == "尾盘确认" else "09:25:50", rules[name]["reasons"][0])
        for case in ("after-close", "no-tape", "missing", "delayed", "below", "early", "stale", "bare",
                     "indicative", "position"):
            with self.subTest(case=case):
                status, rules = replay(case)
                self.assertEqual(status, before)
                absent = case in ("after-close", "no-tape")
                self.assertIs(rules["弱转强"]["hit"], None if absent else True)
                for name in ("一进二", "竞价确认"):
                    self.assertIs(rules[name]["hit"], None if absent or case in ("missing", "delayed")
                                  else case != "below")
                self.assertIs(rules["尾盘确认"]["hit"], None if absent or case in (
                    "early", "stale", "bare", "indicative") else case != "position")

    def test_unranked_hard_veto_keeps_the_quote_and_halts_an_original_opportunity(self):
        from tests.test_session_signals import confirmed
        from tianshu.outbox import public_outbox
        history(self.db)
        data, permit, now = confirmed()
        screen = data["screen"]["payload"]
        screen["confirmation"]["market_risk"].update(blocked=True, reason="合成市场风险")
        screen["quotes"]["items"][0]["speed_pct"] = -1
        ingest_session(self.db, data, permit, now)
        view = public_session(self.db, now, False)
        first, other = view["rows"]
        self.assertFalse(first.get("screens"))
        self.assertEqual(first["price"], "10.4")
        for row in (first, other):
            self.assertIn("市场硬风险", row["risk_stop"]["reasons"])
            self.assertFalse(row["formal"])
        end = save_close(self.db)
        original, current = list_runs(self.db, end)[0], public_runs(self.db, end, False)[0]
        row = current["rows"][0]
        self.assertEqual(original["rows"][0]["status"], "eligible")
        self.assertEqual((row["original_status"], row["status"], row["notification"]),
                         ("eligible", "blocked", "风险拦截"))
        report = public_reviews(self.db, end, False)[0]["rows"][0]
        self.assertEqual(report["status"], "eligible")
        self.assertIn("市场硬风险", report["plan"])
        notice = next(n for n in public_outbox(self.db, end, False)["items"] if n["signal_id"] == row["signal_id"])
        self.assertEqual(notice["state"], "风险拦截")

    def test_a_distinct_daily_batch_cannot_treat_an_unresolved_stop_as_clearance(self):
        from tests.test_session_signals import confirmed
        history(self.db)
        data, permit, now = confirmed()
        screen = data["screen"]["payload"]
        screen["confirmation"]["securities"][A]["riskScore"] = 85
        ingest_session(self.db, data, permit, now)
        d, r, p = json.loads(_canonical(list(close_inputs())).replace(BATCH, "other-closing-batch"),
                             parse_float=Decimal)
        end = datetime.fromisoformat(r["as_of"])
        save(self.db, analyze(d, r, end, p), end)
        report = public_reviews(self.db, end, False)[0]
        self.assertIsNone(report["session_at"])
        first, second = report["rows"]
        self.assertNotIn("screens", first)
        self.assertNotIn("intraday_signals", first)
        self.assertIn("既有硬风险", first["plan"])
        self.assertNotIn("risk_stop", second)
        live, other = public_runs(self.db, end, False)[0]["rows"]
        self.assertEqual((live["status"], other["status"]), ("blocked", "eligible"))
        from tests.test_study import study_fixture
        from tianshu.study import save_study, public_studies
        _, study, grant = study_fixture()
        days = [DAY, "2026-07-08", "2026-07-09"]
        study.update(mode="daily", start_date=DAY, end_date=DAY, horizons=[2], conditions=[])
        study["calendar"].update(known_at=end.isoformat(), days={d: True for d in days})
        grant.update(mode="daily", start_date=DAY, through_date=days[-1], valid_until="2026-07-10T16:00:00+08:00")
        for day in days[1:]:
            decision = save_close(self.db, day)
            for entity in (A, B):
                study["conditions"].append(dict(source="unit-local", evidence_ref="unit-checked",
                    entity_id=entity, trade_date=day, known_at=decision.isoformat(), corporate_action=False,
                    limit="none", trade_status="traded", buyable=True, sellable=True))
        key, _, _ = save_study(self.db, study, grant, decision)
        result = public_studies(self.db, decision, False, key)["outcomes"]["rows"]
        by_key = {r["entity_id"]: r for r in result}
        self.assertEqual((by_key[A]["status"], by_key[A]["state"], by_key[A]["execution"]),
                         ("eligible", "mature", "blocked"))
        self.assertIsNone(by_key[A]["net_pct"])
        self.assertIn("盘中硬风险", by_key[A]["invalidation_reason"])
        self.assertEqual(by_key[B]["execution"], "simulated")
        backup(self.db, self.db.with_suffix(".audit"))

    def test_intraday_hard_stop_before_next_close_blocks_only_that_stock(self):
        from tests.test_session_signals import confirmed
        from tests.test_study import study_fixture
        from tianshu.study import save_study, public_studies
        start, last = "2026-07-06", "2026-07-08"
        first = save_close(self.db, start)
        data, permit, now = confirmed()
        data["screen"]["payload"]["confirmation"]["securities"][A]["riskScore"] = 85
        ingest_session(self.db, data, permit, now)
        end = save_close(self.db)
        self.assertEqual(public_runs(self.db, end, False)[0]["rows"][0]["status"], "blocked")
        decision = save_close(self.db, last)
        _, spec, grant = study_fixture()
        spec.update(mode="daily", start_date=start, end_date=start, horizons=[2], conditions=[])
        spec["calendar"].update(known_at=first.isoformat(), days={d: True for d in (start, DAY, last)})
        grant.update(mode="daily", start_date=start, through_date=last, valid_until="2026-07-10T16:00:00+08:00")
        for day, at in ((DAY, end), (last, decision)):
            for entity in (A, B):
                spec["conditions"].append(dict(source="unit-local", evidence_ref="unit-checked", entity_id=entity,
                    trade_date=day, known_at=at.isoformat(), corporate_action=False, limit="none",
                    trade_status="traded", buyable=True, sellable=True))
        key, _, _ = save_study(self.db, spec, grant, decision)
        rows = {r["entity_id"]: r for r in public_studies(self.db, decision, False, key)["outcomes"]["rows"]}
        self.assertEqual((rows[A]["entry_interrupted"], rows[A]["invalidated"], rows[A]["invalidation_date"],
                          rows[A]["execution"], rows[A]["net_pct"]), (True, True, DAY, "blocked", None))
        self.assertEqual(rows[A]["observed_pct"], rows[B]["observed_pct"])
        self.assertEqual(rows[B]["execution"], "simulated")

    def test_unscreened_quote_shows_only_known_unresolved_daily_holds(self):
        for name in ("合成0", "同码异名"):
            with self.subTest(name=name):
                db = self.db.with_name(name + ".sqlite")
                prior = save_close(db, _previous(DAY))
                original, = list_runs(db, prior)
                batch, rights = event_fixture(original)
                packet, permit, now = screen_fixture()
                packet.pop("screen")
                permit["master"]["securities"][A]["name"] = name
                ingest_session(db, packet, permit, now)
                first = batch["events"][0]
                correction = revision(first, "changed", "correct", "unknown", "合成更正")
                release = revision(correction, "clear", "resolve", "resolved", "合成正式解除")
                for i, event in enumerate((first, correction, release), 1):
                    ingest_events(db, batch | {"events": [event]}, rights, now + timedelta(seconds=i))

                before = public_session(db, now, False)["rows"]
                self.assertNotIn("event_hold", before[0])
                self.assertEqual(before[0]["name"], name)
                for seconds in (1, 2):
                    view = public_session(db, now + timedelta(seconds=seconds), False)
                    row, other = view["rows"]
                    self.assertFalse(view["formal"])
                    self.assertEqual(row["event_hold"], "block")
                    self.assertNotIn("event_hold", other)
                    for key in ("price", "status", "name", "source_time"):
                        self.assertEqual(row[key], before[0][key])
                end = now + timedelta(seconds=3)
                self.assertNotIn("event_hold", public_session(db, end, False)["rows"][0])
                self.assertEqual(list_runs(db, end)[0]["rows"][0]["status"], original["rows"][0]["status"])

    def test_opening_ranking_and_momentum_use_only_prior_bars_and_are_not_formal(self):
        history(self.db)
        opening, permit, moment = screen_fixture(True)
        ingest_session(self.db, opening, permit, moment)
        initial = public_session(self.db, moment, False)
        self.assertEqual(initial["screens"][0]["count"], 1)
        self.assertEqual(initial["rows"][0]["screens"][0]["first_price"], "10.2")
        data, permit, now = screen_fixture()
        data["screen"]["payload"]["quotes"]["items"][0]["open_cny"] = Decimal("10.2")
        data["observations"][:0] = opening["observations"]
        data["clock_samples"][:0] = opening["clock_samples"]
        self.assertTrue(ingest_session(self.db, data, permit, now))
        self.assertFalse(ingest_session(self.db, data, permit, now))
        with patch("tianshu.session_selection.momentum_ranking", side_effect=AssertionError):
            result = public_session(self.db, now, False)
        self.assertEqual(result["screens"][1]["order"], [A, B])
        auction, momentum = result["rows"][0]["screens"]
        self.assertEqual(auction["state"], "窗口已结束")
        self.assertEqual(momentum["state"], "原报价仍及时，资格待核")
        self.assertFalse(auction["formal"] or momentum["formal"] or result["formal"])
        public = json.dumps(result)
        self.assertNotIn("observation_id", public)
        self.assertNotIn("synthetic-funds", public)
        self.assertNotIn("private-", public)
        stale = public_session(self.db, now + timedelta(seconds=5), False)
        self.assertEqual(stale["rows"][0]["screens"][1]["state"], "报价时效待核")
        raw = data.pop("screen")
        data.update(as_of=ts("10:00:06"))
        tick = deepcopy(data["observations"][-2])
        tick.update(source_time=ts("10:00:05"), received_time=ts("10:00:06"))
        tick["payload"]["price_cny_unadjusted"] = Decimal("10.6")
        data["observations"].append(tick)
        now += timedelta(seconds=6)
        ingest_session(self.db, data, permit, now)
        changed = public_session(self.db, now, False)["rows"][0]
        self.assertIn("报价已变", changed["screens"][1]["state"])
        self.assertEqual(changed["screens"][1]["first_price"], "10.4")
        daily, ref, grant = close_inputs()
        now = datetime.fromisoformat(ref["as_of"])
        # An independent end-of-day receipt must reconcile identical inputs.
        p = raw["payload"]
        for field in ("kind", "valid_until"):
            del p[field]
        for q in p["quotes"]["items"]:
            del q["observation_id"]
        p.update(mode="daily", upstream="unit-partition", current_seals=dict(count=0, items=[]),
                 known_at=ref["as_of"])
        raw.update(source_time=ref["as_of"], received_time=ref["as_of"], source="unit-bars")
        daily["market"]["momentum"] = raw
        p["quotes"]["items"][0]["speed_pct"] = 1
        with self.assertRaisesRegex(ValueError, "对账"):
            save(self.db, analyze(daily, ref, now, grant), now)
        p["quotes"]["items"][0]["speed_pct"] = 0
        with patch("tianshu.momentum.momentum_ranking", side_effect=AssertionError):
            save(self.db, analyze(daily, ref, now, grant), now)
        daily = public_runs(self.db, now, False, focus="latest")[0]
        scope = result["session_scope"]
        self.assertNotIn("batch_id", result)
        self.assertEqual(scope, daily["session_scope"])
        for change in (dict(batch_id="different"), dict(mode="historical"), dict(trade_date=_previous(DAY))):
            self.assertNotEqual(scope, session_scope(daily | change))
        review = public_reviews(self.db, now, False)[0]["rows"][0]
        self.assertEqual([s["first_price"] for s in review["screens"]], ["10.2", "10.4"])
        self.assertEqual(review["price"], "10")
        paths = [s["after"] for s in review["screens"]]
        self.assertEqual([p["close_change_pct"] for p in paths], ["-1.96", "-3.85"])
        self.assertTrue(all(p["direction"] == "转弱" and p["mae_pct"] is None for p in paths))
        backup(self.db, self.db.with_suffix(".copy"))

    def test_incomplete_is_not_a_zero_and_an_identical_publication_cannot_be_renewed(self):
        data, permit, now = screen_fixture()
        ingest_session(self.db, data, permit, now)
        item = public_session(self.db, now, False)["screens"][0]
        self.assertIsNone(item["count"])
        self.assertIn("五十九", item["gap"])
        data["as_of"] = ts("10:00:01")
        now += timedelta(seconds=1)
        with self.assertRaises(ValueError):
            ingest_session(self.db, data, permit, now)
        screen = data["screen"]
        p = screen["payload"]
        screen.update(source_time=data["as_of"], received_time=data["as_of"])
        p.update(captured_at=data["as_of"], known_at=data["as_of"])
        for item in p["quotes"]["items"]:
            item["speed_pct"] = -1
        ingest_session(self.db, data, permit, now)
        view = public_session(self.db, now, False)
        self.assertEqual(view["screens"][0]["count"], 0)
        self.assertIn("涨速为负", view["rows"][0]["prefilters"][0]["reasons"])
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE session_screens SET frozen='{}'")
        with self.assertRaises(ValueError):
            public_session(self.db, now, False)
        with self.assertRaises(ValueError):
            backup(self.db, self.db.with_suffix(".copy"))

    def test_missing_independent_scope_does_not_block_the_underlying_quotes(self):
        data, permit, now = screen_fixture()
        del permit["market_roster"]
        ingest_session(self.db, data, permit, now)
        view = public_session(self.db, now, False)
        self.assertIn("名册", view["screens"][0]["gap"])
        self.assertEqual(view["coverage"]["available"], 2)

    def test_opening_rejects_a_different_name_and_checks_the_shared_close_once(self):
        data, ref, grant = close_inputs(_previous(DAY))
        data["evidence"][1]["name"] = grant["master"]["securities"][B]["name"] = "合成旧名"
        prior = datetime.fromisoformat(ref["as_of"])
        save(self.db, analyze(data, ref, prior, grant), prior)
        snapshot, permit, now = screen_fixture(True)
        with patch("tianshu.pool_archive._bar_source", wraps=_bar_source) as verify:
            ingest_session(self.db, snapshot, permit, now)
            self.assertEqual(verify.call_count, 1)
        view = public_session(self.db, now, False)
        self.assertEqual(view["coverage"]["available"], 2)
        self.assertIsNone(view["screens"][0]["count"])
        self.assertIn("相邻交易日", view["screens"][0]["gap"])

    def test_reject_future_unsupported_and_misbound_packets_atomically(self):
        for target, update in [
                ("screen", dict(source="unit-clock")), ("payload", dict(current_seals={})),
                ("payload", dict(known_at=ts("10:01:00"))), ("payload", dict(mode="daily")),
                ("payload", dict(batch_id="other")), ("quote", dict(observation_id="other")),
                ("quote", dict(price_cny=10)), ("quote", dict(received_time=ts("09:59:52")))]:
            data, permit, now = screen_fixture()
            packet = data["screen"]
            payload = packet["payload"]
            {"screen": packet, "payload": payload, "quote": payload["quotes"]["items"][0]}[target].update(update)
            with self.subTest(change=update), self.assertRaises(ValueError):
                ingest_session(self.db, data, permit, now)
            self.assertIsNone(public_session(self.db, now, False))
