"""Fictional receipts and a virtual clock through the real local writer. Never send."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_events import event_fixture
from tests.test_session import A, B, BATCH, DAY, packet, ts
from tests.test_session_selection import close_inputs, history, screen_fixture, save_close
from tianshu.archive import backup, list_runs, save
from tianshu.events import ingest_events
from tianshu.facts import _canonical, _fingerprint
from tianshu.outbox import public_outbox
from tianshu.pipeline import analyze
from tianshu.pool_archive import public_pools
from tianshu.review import public_reviews
from tianshu.session_store import ingest_session, public_session


def copy_test_db(source, target):
    shutil.copyfile(source, target)
    Path(target).chmod(0o600)


def observed(when, kind="trade", value=10):
    tick = packet(A, when, kind, value)
    tick["source"], tick["payload"]["upstream"] = "unit-quote", "unit-origin"
    if kind == "trade":
        tick["payload"]["reference_close_cny"] = 10
    return tick


def confirmed(opening=False, reentry=False):
    data, grant, now = screen_fixture(opening)
    screen = data["screen"]["payload"]
    quote = data["observations"][0]
    scope = dict(trade_date=DAY, batch_id=BATCH, source="unit-book", valid_until=ts("15:00:00"))
    level = dict(price_cny=Decimal("10.2" if opening else "10.4"), volume_shares=1 if opening else 20_000_000,
                 invalid_below_cny=Decimal("10.1"))
    rule = dict(scope, version="local-1", known_at=ts("09:00:00"), evidence_ref="private-original-levels",
                levels={screen["kind"]: {A: level}})
    if reentry:
        rule["reentry"] = dict(version="measured-1", measured_at=ts("08:15:00"), evidence_ref="private-measures",
                               cooldown_seconds=4, hysteresis_cny=Decimal("0.4"))
    grant["signal_policy"] = rule
    risk = dict(covered=True, blocked=False, reason="合成核验范围内未触发")
    detail = dict(entity_id=A, sector="样本行业", evidence_ref="private-stock-risk",
                  source_time=quote["source_time"], riskScore=21, sector_risk=dict(risk),
                  announcements=dict(source="unit-book", covered=True, items=[]))
    if opening:
        detail["turnover_pct"] = 1
    else:
        # Unequal raw scores require no historical candidate ordering.
        screen.update(candidates=None, stages=None)
        screen["quotes"]["items"][0]["speed_pct"] = 1
        data["observations"].append(observed("09:59:50", "move", "合成同批异动"))
    screen["confirmation"] = dict(scope, market_risk=dict(risk), known_at=screen["captured_at"],
                                  upstream="unit-origin", evidence_ref="private-market-risk", securities={A: detail})
    return data, grant, now


def preseal_frame():
    data, grant, now = confirmed()
    # A real trade receipt and raw aggregate quote. No caller-supplied event,
    # ranking, prior board list or closing result is accepted by this entry.
    data["observations"].pop()
    p = data["screen"]["payload"]
    for name in ("board", "max_items", "sectors", "scan_seals", "stages", "candidates"):
        p.pop(name)
    p.update(kind="preseal", start="cold-continuous")
    for quote in p["quotes"]["items"]:
        quote.pop("prior")
        quote.update(big_net_cny=0, super_net_cny=0, is_st=False, tradable=True,
                     speed_pct=3, float_cap_cny=5_000_000_000)
    second = data["observations"][1]
    second["payload"]["price_cny_unadjusted"] = 11
    p["quotes"]["items"][1].update(price_cny=11, high_cny=11, pct=10, seal_shares=5_000_000,
                                     observation_id=_fingerprint(second))
    levels = grant["signal_policy"]["levels"]
    levels["preseal"] = levels.pop("momentum")
    return data, grant, now


def opening_to_preseal():
    """Synthetic matched prints, then independent continuous trades on the same tape."""
    opening, grant, _ = confirmed(opening=True)
    opening = json.loads(_canonical(opening).replace("09:25:50", "09:25:00")
                         .replace("09:25:51", "09:25:02").replace("09:26:00", "09:25:06"), parse_float=Decimal)
    items = opening["screen"]["payload"]["opening"]["items"]
    for item, tick in zip(items, opening["observations"]):
        item["observation_id"] = _fingerprint(tick)
    for field in ("volume_shares", "amount_cny", "main_net_cny"):
        items[0][field] *= 100
    frame, permission, now = preseal_frame()
    grant["signal_policy"]["levels"].update(permission["signal_policy"]["levels"])
    permission["signal_policy"] = deepcopy(grant["signal_policy"])
    payload = frame["screen"]["payload"]
    payload["start"] = "continue"
    payload["quotes"]["items"][0].update(open_cny=Decimal("10.2"), amount_cny=204_000_000)
    frame["observations"][:0] = deepcopy(opening["observations"])
    frame["clock_samples"][:0] = deepcopy(opening["clock_samples"])
    return (opening, grant, datetime.fromisoformat(opening["as_of"])), (frame, permission, now)


def simultaneous():
    first, grant, instant = preseal_frame()
    later, _, _ = confirmed()
    levels = grant["signal_policy"]["levels"]
    levels["momentum"] = deepcopy(levels["preseal"])
    first["observations"].append(later["observations"][-1])
    later["observations"] = deepcopy(first["observations"])
    p = later["screen"]["payload"]
    p["scan_seals"] = dict(count=1, items=[B])
    for q, original in zip(p["quotes"]["items"], first["screen"]["payload"]["quotes"]["items"]):
        q.update({k: v for k, v in original.items() if k in q})
    return first, grant, instant, later


def preseal_close(frames):
    raw, ref, grant = close_inputs()
    first = raw["evidence"][0]["bar"]["payload"]
    first.update(open=10, close=11)
    raw["observations"][0]["payload"]["close_cny_unadjusted"] = ref["closes"][A] = 11
    breadth = raw["market"]["breadth"]
    breadth["payload"].update(qualified_flat=1, qualified_up=1)
    shots = []
    for frame in frames:
        p = frame["screen"]["payload"]
        quotes = deepcopy(p["quotes"])
        for q in quotes["items"]:
            q.pop("observation_id")
        shots.append(dict(captured_at=p["captured_at"], quotes=quotes))
    packet = deepcopy(breadth)
    packet["payload"] = {k: packet["payload"][k] for k in
                         ("batch_id", "trade_date", "entity_id", "upstream", "evidence_ref", "known_at")}
    packet["payload"].update(mode="daily", universe_count=2, observed_count=2,
                             current_seals=dict(count=1, items=[A]),
                             snapshots=dict(start="cold-continuous", scans=dict(count=len(shots), items=shots)))
    raw["market"]["preseal"] = packet
    return raw, ref, grant


def opening_close(opening, frames):
    raw, ref, grant = preseal_close(frames)
    raw["evidence"][0]["bar"]["payload"]["open"] = Decimal("10.2")
    raw["market"]["preseal"]["payload"]["snapshots"]["start"] = "cold-open"
    auction = deepcopy(raw["market"]["preseal"])
    auction["source_time"] = ts("15:08:00")
    payload = auction["payload"]
    payload.pop("snapshots")
    payload.update({k: deepcopy(opening["screen"]["payload"][k]) for k in ("captured_at", "opening", "prior_seals")})
    payload.update(source_order=None, sectors=None)
    raw["market"]["auction"] = auction
    return raw, ref, grant


def tick(data, when, price):
    next_data = deepcopy(data)
    next_data.pop("screen", None)
    next_data["as_of"] = ts(when)
    next_data["observations"].append(observed(when, value=price))
    return next_data, datetime.fromisoformat(ts(when))


def repeat(data, when):
    next_data = deepcopy(data)
    stamp = ts(when)
    next_data["as_of"] = stamp
    screen = next_data["screen"]
    screen.update(source_time=stamp, received_time=stamp)
    p = screen["payload"]
    p.update(captured_at=stamp, known_at=stamp)
    p["confirmation"]["known_at"] = stamp
    return next_data, datetime.fromisoformat(stamp)


def pending(db, now):
    return [i for i in public_outbox(db, now, False)["items"] if i.get("intraday")]


class SessionSignalTests(TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.base = Path(tmp.name) / "history.db"
        history(cls.base)

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.db = Path(tmp.name) / "trial.db"
        copy_test_db(self.base, self.db)

    def test_copy_private(self):
        self.db.chmod(0o644)
        copy_test_db(self.base, self.db)
        self.assertEqual(self.db.stat().st_mode & 0o777, 0o600)

    def test_scan_needs_a_traded_share_at_every_distinct_price_before_any_signal(self):
        # Low = open = 10, high = 10.5, latest = 10.4, exactly 20 million shares.
        for frame in (confirmed, preseal_frame):
            for bound, step in (("200000000.90", "-0.01"), ("209999999.40", "0.01")):
                with self.subTest(frame=frame.__name__, bound=bound):
                    db = self.db.with_name(frame.__name__ + bound + ".db")
                    copy_test_db(self.base, db)
                    data, grant, now = frame()
                    item = data["screen"]["payload"]["quotes"]["items"][0]
                    item["amount_cny"] = Decimal(bound) + Decimal(step)
                    with self.assertRaisesRegex(ValueError, "四价"):
                        ingest_session(db, data, grant, now)
                    self.assertFalse(pending(db, now))
                    item["amount_cny"] = Decimal(bound)
                    ingest_session(db, data, grant, now)
                    self.assertTrue(public_session(db, now, False)["formal"])
                    self.assertEqual([i["state"] for i in pending(db, now)], ["待审核"])

    def test_a_bare_print_cannot_hide_same_time_details_or_reversing_volume(self):
        for case in ("same_time", "two_details", "reversal", "price_limit", "screen_limit", "consistent"):
            with self.subTest(case=case):
                db = self.db.with_name(case+".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                item = data["screen"]["payload"]["quotes"]["items"][0]
                first = data["observations"][0]

                def more(shares, when="09:59:52", at="09:59:50"):
                    tick = deepcopy(first)
                    tick.update(received_time=ts(when), source_time=ts(at))
                    tick["payload"]["trade_detail"] = dict(name="合成0", volume=shares, volume_unit="share",
                        amount=shares*10 + 100, amount_unit="CNY", low_cny=10, high_cny=item["high_cny"],
                        open_cny=10, turnover_pct=3)
                    return tick

                if case == "two_details":
                    data["observations"].extend([more(20_000_000), more(10_000, "09:59:53")])
                elif case == "reversal":
                    data["observations"].extend([more(40_000_000, "09:59:46", "09:59:45"), more(20_000_000)])
                elif case == "screen_limit":
                    item["low_cny"] = 8
                elif case == "price_limit":
                    wrong = more(20_000_000)
                    wrong["payload"]["trade_detail"]["low_cny"] = 8
                    data["observations"].append(wrong)
                elif case == "same_time":
                    data["observations"].append(more(10_000))
                else:
                    data["observations"].append(more(20_000_000))
                if case in ("same_time", "screen_limit"):
                    with self.assertRaisesRegex(ValueError, "冲突|涨跌停"):
                        ingest_session(db, data, grant, now)
                else:
                    self.assertTrue(ingest_session(db, data, grant, now))
                    view = public_session(db, now, False)
                    self.assertEqual(view["rows"][0]["status"], "观察" if case == "consistent" else "冲突")
                self.assertEqual(len(pending(db, now)), int(case == "consistent"))

    def test_late_trade_details_recheck_the_trigger_without_replacing_a_newer_price(self):
        from tests.test_refresh import Clock, controls
        from tianshu.refresh import refresh_source

        for case in ("newer", "same", "cross", "confirmed", "one_share"):
            with self.subTest(case=case):
                db = self.db.with_name(case+".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                data["focus"] = []
                correction = deepcopy(data["observations"][0])
                qty = {"confirmed": 20000000, "one_share": 1}.get(case, 10000)
                amount = Decimal("10.4") if qty == 1 else qty*10 + 100
                correction["payload"]["trade_detail"] = dict(name="合成0", volume=qty, volume_unit="share",
                    amount=amount, amount_unit="CNY", low_cny=10, high_cny=Decimal("10.5"),
                    open_cny=10, turnover_pct=3)
                if case == "cross":
                    earlier = deepcopy(data)
                    earlier.pop("screen")
                    earlier["as_of"] = ts("09:59:54")
                    earlier["observations"].append(dict(correction, received_time=ts("09:59:53")))
                    prior = json.loads(_canonical([earlier, grant]).replace(BATCH, "earlier"), parse_float=Decimal)
                    ingest_session(db, *prior, datetime.fromisoformat(earlier["as_of"]))
                    with self.assertRaisesRegex(ValueError, "实收冲突"):
                        ingest_session(db, data, grant, now)
                    self.assertFalse(pending(db, now))
                    continue
                ingest_session(db, data, grant, now)
                self.assertTrue(public_session(db, now, False)["formal"])
                if case == "newer":
                    data, later = tick(data, "10:00:01", Decimal("10.5"))
                    ingest_session(db, data, grant, later)
                clock = Clock()
                policy = controls()
                del policy["fallback"]

                def fetch(name, keys):
                    self.assertEqual((name, keys), ("primary", [A]))
                    return [dict(correction, received_time=clock().isoformat())]

                event = observed("10:00:02", "move", "合成量额复查")
                stats = refresh_source(db, policy, fetch, clock=clock, events=[event])
                result = public_session(db, clock(), False)
                self.assertEqual(result["formal"], case == "confirmed")
                states = {row["state"] for row in pending(db, clock())}
                self.assertEqual(states, {"待审核"} if case == "confirmed" else {"暂停待核", "已被更新"})
                if case == "newer":
                    self.assertEqual(result["rows"][0]["price"], "10.5")
                    self.assertEqual(stats["corrections"], 1)
                if case == "one_share":
                    self.assertIsNone(result["rows"][0]["price"])

    def test_raw_preseal_persists_first_trigger_cooldown_and_later_veto(self):
        data, grant, now = preseal_frame()
        self.assertTrue(ingest_session(self.db, data, grant, now))
        view = public_session(self.db, now, False)
        self.assertEqual(view["screens"][0]["count"], 1, view["screens"])
        signal, = view["rows"][0]["intraday_signals"]
        self.assertTrue(signal["formal"])
        self.assertIn("起涨", signal["first_reasons"][0])
        self.assertNotIn("preseal_state", json.dumps(view))
        later, at = repeat(data, "10:00:01")
        with self.assertRaisesRegex(ValueError, "重置"):
            ingest_session(self.db, later, grant, at)
        restored = self.db.with_name("new.db")
        backup(self.db, restored)
        later["screen"]["payload"]["start"] = "continue"
        self.assertTrue(ingest_session(restored, later, grant, at))
        view = public_session(restored, at, False)
        self.assertEqual(view["screens"][0]["count"], 0)
        self.assertEqual(view["rows"][0]["intraday_signals"], [signal])
        self.assertEqual(len(pending(restored, at)), 1)
        veto, at = repeat(later, "10:00:02")
        veto["screen"]["payload"]["confirmation"]["market_risk"]["blocked"] = True
        self.assertTrue(ingest_session(restored, veto, grant, at))
        current, = public_session(restored, at, False)["rows"][0]["intraday_signals"]
        self.assertEqual((current["signal_id"], current["version"], current["state"]),
                         (signal["signal_id"], 2, "风险撤回"))

    def test_observation_provider_in_a_consistent_scan_cannot_open_a_signal_or_queue(self):
        for index, alias in enumerate(("TickFlow", "api.tickflow.org", "tickflow.org", "tickflow-quotes")):
            db = self.db.with_name(f"source-{index}.db")
            copy_test_db(self.base, db)
            data, grant, now = confirmed()
            grant["sources"].append(alias)
            screen = data["screen"]["payload"]
            screen["upstream"] = screen["confirmation"]["upstream"] = alias
            for observation in data["observations"]:
                observation["payload"]["upstream"] = alias
            # Keep the scan's evidence internally consistent. Only the origin
            # of this otherwise eligible fictional signal should rule it out.
            for quote in screen["quotes"]["items"]:
                trade, = [r for r in data["observations"] if r["entity_id"] == quote["entity_id"]
                          and r["payload"]["kind"] == "trade"]
                quote["observation_id"] = _fingerprint(trade)
            with self.subTest(alias=alias):
                with self.assertRaises(ValueError):
                    ingest_session(db, data, grant, now)
                self.assertIsNone(public_session(db, now, False))
                self.assertEqual(pending(db, now), [])

    def test_existing_pending_trigger_is_held_if_its_source_is_no_longer_eligible(self):
        from tianshu.session import OBSERVATION_ONLY_FEEDS, _valid_label
        data, grant, now = confirmed()
        ingest_session(self.db, data, grant, now)
        original, = pending(self.db, now)
        self.assertEqual(original["state"], "待审核")
        # Simulate a restart after the source restriction changed.
        with patch("tianshu.session._valid_label", _valid_label.__wrapped__), \
                patch("tianshu.session.OBSERVATION_ONLY_FEEDS", OBSERVATION_ONLY_FEEDS | {"unit-origin"}):
            held, = pending(self.db, now)
            self.assertEqual((held["state"], held["change"]), ("暂停待核", "原始证据待核"))
            self.assertEqual(held["signal_id"], original["signal_id"])
            expired, = pending(self.db, now + timedelta(minutes=1))
            self.assertEqual(expired["state"], "已过期")

    def test_real_writer_atomic_eligibility_dedup_expiry_and_backup(self):
        data, grant, now = confirmed()
        with patch("tianshu.notice_queue.append_step", side_effect=ValueError("中断")):
            with self.assertRaisesRegex(ValueError, "中断"):
                ingest_session(self.db, data, grant, now)
        self.assertIsNone(public_session(self.db, now, False))
        self.assertEqual(pending(self.db, now), [])
        self.assertTrue(ingest_session(self.db, data, grant, now))
        self.assertFalse(ingest_session(self.db, data, grant, now))
        a, b = public_session(self.db, now, False)["rows"]
        self.assertTrue(a["formal"] and a["screens"][0]["formal"])
        self.assertFalse(b["formal"])
        self.assertNotIn("private-", json.dumps(a))
        current, = a["intraday_signals"]
        self.assertEqual(current["first_price"], "10.4")
        second, later = repeat(data, "10:00:01")
        ingest_session(self.db, second, grant, later)
        notice, = pending(self.db, later)
        self.assertEqual((notice["signal_id"], notice["state"], notice["version"]),
                         (current["signal_id"], "待审核", 1))
        self.assertEqual(notice["timings"]["queued"], notice["known_at"])
        self.assertEqual(public_outbox(self.db, later, True)["items"], [])
        dest = self.db.with_name("checked.db")
        backup(self.db, dest)
        self.assertEqual(pending(dest, later), [notice])
        last = now + timedelta(seconds=4, microseconds=998500)
        self.assertTrue(public_session(self.db, last, False)["formal"])
        stale = last + timedelta(microseconds=1)
        state = public_session(self.db, stale, False)
        self.assertFalse(state["formal"])
        self.assertEqual(state["rows"][0]["price"], "10.4")
        self.assertEqual(pending(self.db, stale)[0]["state"], "已过期")
        self.assertEqual(pending(self.db, later)[0]["state"], "已过期")

    def test_same_stock_price_and_volume_are_both_required_and_cannot_override_risk(self):
        for field, expected in (("price", "no_match"), ("volume", "no_match"), ("move", "observe"),
                                ("market", "blocked"), ("sector", "blocked"), ("announcement", "blocked"),
                                ("coverage", "observe"), ("score", "blocked"), ("missing", "observe"),
                                ("timeout", "observe"), ("same_quote", "reject"), ("wrong_batch", "reject"),
                                ("wrong_stock", "reject"), ("future", "reject"), ("external", "reject")):
            with self.subTest(field=field):
                db = self.db.with_name(field + ".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                level = grant["signal_policy"]["levels"]["momentum"][A]
                risk = data["screen"]["payload"]["confirmation"]
                one = risk["securities"][A]
                if field == "price":
                    level["price_cny"] += Decimal(".01")
                elif field == "volume":
                    level["volume_shares"] += 1
                elif field == "move":
                    data["observations"].pop()
                elif field == "market":
                    risk["market_risk"]["blocked"] = True
                elif field == "sector":
                    one["sector_risk"]["blocked"] = True
                elif field == "announcement":
                    one["announcements"].update(covered=False, items=[dict(entity_id=A, title="合成风险",
                        published_at=ts("09:00:00"), known_at=ts("09:59:59"), blocked=True)])
                elif field == "score":
                    one["riskScore"] = 85
                elif field == "missing":
                    one.pop("riskScore")
                elif field == "coverage":
                    one["announcements"]["covered"] = False
                elif field == "timeout":
                    risk["valid_until"] = ts("10:00:00.001")
                elif field == "same_quote":
                    one["source_time"] = ts("09:59:51")
                elif field == "wrong_batch":
                    risk["batch_id"] = "foreign"
                elif field == "wrong_stock":
                    one["entity_id"] = B
                elif field == "future":
                    risk["known_at"] = ts("10:00:01")
                elif field == "external":
                    one["eligible"] = True
                if expected == "reject":
                    with self.assertRaises(ValueError):
                        ingest_session(db, data, grant, now)
                else:
                    ingest_session(db, data, grant, now)
                    row = public_session(db, now, False)["rows"][0]
                    self.assertFalse(row["formal"])
                    self.assertEqual(row["screens"][0]["confirmation"]["status"], expected)
                self.assertEqual(pending(db, now), [])

    def test_new_price_withdrawal_and_independent_close_review_preserve_original(self):
        data, grant, now = confirmed()
        ingest_session(self.db, data, grant, now)
        second, later = tick(data, "10:00:01", 10)
        ingest_session(self.db, second, grant, later)
        changed, original = pending(self.db, later)
        signal, = public_session(self.db, later, False)["rows"][0]["intraday_signals"]
        withdrawal, = signal["changes"]
        self.assertEqual((withdrawal["state"], withdrawal["version"], withdrawal["price"]), ("已撤回", 2, "10"))
        self.assertEqual(datetime.fromisoformat(withdrawal["known_at"]), later)
        self.assertEqual(datetime.fromisoformat(withdrawal["source_time"]), later)
        self.assertEqual(changed["signal_id"], original["signal_id"])
        self.assertEqual((changed["version"], changed["change"], original["state"]), (2, "已撤回", "已撤回"))
        closing_at = save_close(self.db)
        latest = pending(self.db, closing_at)[0]
        self.assertEqual((latest["version"], latest["change"], latest["first_price"]), (3, "收盘撤回", "10.4"))
        review = next(r for r in public_reviews(self.db, closing_at, False) if r["trade_date"] == DAY)["rows"][0]
        seen, = review["intraday_signals"]
        self.assertEqual(seen["state"], "收盘撤回")
        self.assertEqual(seen["changes"], [withdrawal])
        self.assertEqual(datetime.fromisoformat(seen["first_at"]), now)
        self.assertEqual(datetime.fromisoformat(seen["known_at"]), closing_at)
        self.assertEqual(seen["signal_id"], original["signal_id"])
        backup(self.db, self.db.with_name("restored.db"))

    def test_official_hold_between_quotes_vetoes_a_pending_selection(self):
        data, grant, now = confirmed()
        ingest_session(self.db, data, grant, now)
        original = list_runs(self.db, now)[0]
        batch, rights = event_fixture(original)
        later = now + timedelta(seconds=1)
        ingest_events(self.db, batch, rights, later)
        change, first = pending(self.db, later)
        self.assertEqual(change["change"], "风险撤回")
        self.assertEqual(first["state"], "已撤回")
        self.assertFalse(public_session(self.db, later, False)["formal"])
        backup(self.db, self.db.with_name("risk.db"))

    def test_pending_news_cannot_weaken_a_price_withdrawal(self):
        from tests.test_events import revision
        data, grant, now = confirmed(reentry=True)
        ingest_session(self.db, data, grant, now)
        lower, stamp = tick(data, "10:00:01", 10)
        ingest_session(self.db, lower, grant, stamp)
        batch, rights = event_fixture(list_runs(self.db, stamp)[0])
        event, = batch["events"]
        event["impact"] = "unknown"
        checked = stamp + timedelta(seconds=1)
        ingest_events(self.db, batch, rights, checked)
        latest, withdrawal, original = pending(self.db, checked)
        self.assertEqual((latest["version"], latest["change"], latest["state"]), (3, "已撤回", "暂停待核"))
        self.assertEqual(latest["signal_id"], original["signal_id"])
        self.assertEqual(withdrawal["price"], "10")
        other = self.db.with_name("veto.db")
        backup(self.db, other)
        checked += timedelta(seconds=1)
        veto = revision(event, "veto", "correct", "risk", "合成证实风险")
        ingest_events(other, batch | {"events": [veto]}, rights, checked)
        self.assertEqual(pending(other, checked)[0]["change"], "风险撤回")

        released = revision(event, "verified", "resolve", "resolved", "合成核清")
        ingest_events(self.db, batch | {"events": [released]}, rights, checked)
        row = public_session(self.db, checked, False)["rows"][0]
        self.assertFalse(row.get("event_hold") or row["formal"])
        signal, = row["intraday_signals"]
        self.assertEqual((signal["state"], signal["version"]), ("已撤回", 3))
        change, = signal["changes"]
        self.assertEqual(datetime.fromisoformat(change["known_at"]), stamp)
        end = save_close(self.db)
        self.assertEqual(pending(self.db, end)[0]["change"], "收盘撤回")

    def test_reentry_needs_post_reset_event_cooldown_and_hysteresis(self):
        for label, pos, price, new_move, measured in (
                ("ok", "10:00:05", 10, "10:00:04", True),
                ("band", "10:00:05", Decimal("10.01"), "10:00:04", True),
                ("early", "10:00:04", 10, "10:00:03", True),
                ("previous", "10:00:05", 10, None, True),
                ("second-dip", "10:00:05", 10, "10:00:04.8", True),
                ("old-event", "10:00:09", 10, "10:00:04", True),
                ("same", "10:00:05", 10, "10:00:01", True),
                ("expired", "10:00:10", 10, "10:00:09", True),
                ("no_policy", "10:00:05", 10, "10:00:04", False)):
            with self.subTest(case=label):
                db = self.db.with_name(label + ".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed(reentry=measured)
                data["observations"].append(observed("09:59:59", "move", "原回撤前的另一异动"))
                ingest_session(db, data, grant, now)
                # A first dip after expiry cannot create a withdrawal or a right to re-enter.
                lower, stamp = tick(data, "10:00:06" if label == "expired" else "10:00:01", price)
                ingest_session(db, lower, grant, stamp)
                if label in ("second-dip", "old-event"):
                    rebound, _ = tick(lower, "10:00:03", Decimal("10.4"))
                    lower, stamp = tick(rebound, "10:00:04.5", 10)
                    ingest_session(db, lower, grant, stamp)
                fresh, later = repeat(data, pos)
                trade = observed(pos, value=Decimal("10.4"))
                if label == "ok":
                    # The auxiliary lot/wan display cannot resolve a two-share
                    # change. It must neither certify nor veto this increment.
                    trade["payload"]["trade_detail"] = dict(name="合成0", volume=200_000, volume_unit="lot",
                                                            amount=20_000, amount_unit="wan_cny")
                fresh["observations"] = lower["observations"] + [trade]
                if new_move:
                    fresh["observations"].append(observed(new_move, "move", "新异动原件"))
                p = fresh["screen"]["payload"]
                p["quotes"]["items"][0].update(source_time=ts(pos), received_time=ts(pos),
                                                observation_id=_fingerprint(trade))
                # B is also required for the complete ranking. Do not let its
                # first quote age beyond fifteen seconds during the cooldown.
                other = deepcopy(fresh["observations"][1])
                other.update(source_time=ts(pos), received_time=ts(pos))
                fresh["observations"].append(other)
                p["quotes"]["items"][1].update(source_time=ts(pos), received_time=ts(pos),
                                                observation_id=_fingerprint(other))
                p["sectors"]["items"][0].update(source_time=ts(pos), received_time=ts(pos))
                p["confirmation"]["securities"][A]["source_time"] = ts(pos)
                # Synthetic exact totals. Each observed dip and subsequent
                # recovery needs at least one traded share at each new price.
                if label == "ok":
                    for shares, cash in ((0, "0"), (1, "10.4"), (2, "20.39"), (2, "20.41")):
                        bad = deepcopy(fresh)
                        q = bad["screen"]["payload"]["quotes"]["items"][0]
                        q["volume_shares"] += shares
                        q["amount_cny"] += Decimal(cash)
                        with self.subTest(shares=shares, cash=cash), self.assertRaisesRegex(ValueError, "增量"):
                            ingest_session(db, bad, grant, later)
                        self.assertEqual(pending(db, later)[0]["change"], "已撤回")
                q = p["quotes"]["items"][0]
                cycles = 2 if label in ("second-dip", "old-event") else 1
                q["volume_shares"] += 2 * cycles
                q["amount_cny"] += (price + Decimal("10.4")) * cycles
                ingest_session(db, fresh, grant, later)
                changes = pending(db, later)
                expected = label == "ok"
                self.assertEqual(changes[0]["version"], {"ok": 3, "expired": 1}.get(label, 2))
                self.assertEqual(len({i["signal_id"] for i in changes}), 1)
                self.assertEqual(public_session(db, later, False)["formal"], expected)
                if expected:
                    signal, = public_session(db, later, False)["rows"][0]["intraday_signals"]
                    self.assertEqual([(v["state"], datetime.fromisoformat(v["known_at"])) for v in signal["changes"]],
                                     [("已撤回", stamp), ("有效", later)])
                    backup(db, db.with_suffix(".backup"))

    def test_close_board_join_is_per_stock_and_keeps_auction_distinct_from_daily_cash(self):
        for case, status in (("limit", "冲突"), ("cash", "冲突"), ("split", "观察"),
                             ("wrong_split", "冲突"), ("no_split", "成交额待核"),
                             ("late_bar", "成交额待核")):
            with self.subTest(case=case):
                db = self.db.with_name(case + ".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                ingest_session(db, data, grant, now)
                data.pop("screen")
                data["as_of"] = ts("15:02:00")
                grant["calendar"]["phase"] = "收盘及盘后"
                raw, ref, permission = close_inputs()
                for i, key in enumerate((A, B)):
                    amount = 300_000_000
                    if key == A and case in ("cash", "split", "no_split"):
                        amount -= 11_000
                    board = dict(first_at=ts("14:00:00"), last_at=ts("14:00:00"), breaks=0, sealed=True,
                                 seal_shares=5_000_000, previous_streak=0, sector_streak=1, amount_cny=amount)
                    tick = observed("15:00:00", "close", 11)
                    tick["entity_id"] = key
                    tick["payload"].update(entity_id=key, board=board, reference_close_cny=10, valid_until=ts("16:00:00"))
                    data["observations"].append(tick)
                    raw["observations"][i]["payload"]["close_cny_unadjusted"] = ref["closes"][key] = 11
                    raw["evidence"][i]["bar"]["payload"]["close"] = 11
                raw["market"]["breadth"]["payload"].update(qualified_flat=0, qualified_up=2)
                if case == "limit":
                    raw["evidence"][0]["bar"]["payload"].update(upper_limit=12, lower_limit=8, limit_pct=20)
                if case == "late_bar":
                    # A 15:00 quote does not date a separate full-day turnover.
                    ref["as_of"] = raw["evidence"][0]["known_at"] = ts("15:35:00")
                    bar = raw["evidence"][0]["bar"]
                    bar.update(source_time=ts("15:30:00"), received_time=ts("15:31:00"))
                    bar["payload"]["known_at"] = ts("15:34:00")
                if case.endswith("split"):
                    ref["as_of"] = raw["evidence"][0]["known_at"] = ts("15:35:00")
                    raw["observations"][0].update(source_time=ts("15:30:00"), received_time=ts("15:31:00"))
                    if case != "no_split":
                        raw["evidence"][0]["amount_parts"] = dict(auction_cny=299_989_000,
                            after_hours_cny=11_000, total_wan_cny=30_000)
                ingest_session(db, data, grant, datetime.fromisoformat(data["as_of"]))
                end = datetime.fromisoformat(ref["as_of"])
                run = analyze(raw, ref, end, permission)
                save(db, run, end)
                review = public_reviews(db, end, False)[0]
                row = run["rows"][0]
                pools = public_pools(db, end, False, row["signal_id"], row["snapshot_id"])
                chart = next(p for p in pools["pools"] if p["name"] == "涨停图谱")
                expected = [A, B] if case == "split" else [B]
                self.assertEqual([r["entity_id"] for r in chart["members"]], expected)
                self.assertEqual(review["ladder"], [dict(members=expected, streak=1)])
                self.assertEqual(review["rows"][0]["session_status"], status)
                self.assertEqual(review["rows"][0]["intraday_signals"][0]["state"],
                                 "收盘确认" if case == "split" else "收盘待核")
                self.assertEqual(Decimal(row["amount"]), 300_000_000)
                rules = {p["name"]: p for p in pools["rows"][0]["patterns"]}
                self.assertIs(rules["首板"]["hit"], True if case == "split" else None)
                if case == "split":
                    # 55m / 299,989,000 auction turnover. The 11k after hours
                    # are not in the denominator (55m / 300m = 0.183333333).
                    self.assertIn("0.183340056", rules["首板"]["reasons"][-1])
                self.assertNotIn("_auction_cny", json.dumps([review, pools]))

    def test_final_bar_checks_trigger_again_even_without_a_second_tape(self):
        for choice, status in (("withdraw", "收盘撤回"), ("keep", "收盘确认"), ("conflict", "收盘更正")):
            with self.subTest(choice=choice):
                db = self.db.with_name(choice + ".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                if choice == "keep":
                    grant["signal_policy"]["levels"]["momentum"][A].update(
                        price_cny=10, invalid_below_cny=Decimal("9.9"))
                ingest_session(db, data, grant, now)
                raw, ref, permission = close_inputs()
                if choice == "conflict":
                    raw["evidence"][0]["bar"]["payload"]["high"] = Decimal("10.3")
                end = datetime.fromisoformat(ref["as_of"])
                run = analyze(raw, ref, end, permission)
                save(db, run, end)
                save(db, run, end)
                latest, initial = pending(db, end)
                self.assertEqual((latest["change"], latest["version"], initial["first_price"]), (status, 2, "10.4"))
                reviewed = public_reviews(db, end, False)[0]["rows"][0]
                self.assertEqual(reviewed["intraday_signals"][0]["state"], status)
                self.assertEqual(reviewed["status"], run["rows"][0]["status"])

    def test_a_same_quote_cannot_be_promoted_by_replaying_or_mutating_the_policy(self):
        data, grant, now = confirmed()
        ingest_session(self.db, data, grant, now)
        second, later = repeat(data, "10:00:02")
        grant["signal_policy"]["version"] = "changed"
        with self.assertRaises(ValueError):
            ingest_session(self.db, second, grant, later)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("UPDATE session_signals SET frozen=replace(frozen,'10.4','10.5')")
        with self.assertRaises(ValueError):
            public_outbox(self.db, later, False)
        with self.assertRaises(ValueError):
            backup(self.db, self.db.with_name("invalid.db"))

    def test_late_morning_dip_only_withdraws_its_original_window(self):
        # The same source print must mean the same thing before and after lunch.
        for stamp, price, receipt, lost in (
                ("10:00:01", "9.8", "13:00:01", True), ("10:00:01", "9.9", "13:00:01", False),
                ("10:00:06", "9.8", "13:00:01", False), ("13:00:00", "9.8", "13:00:01", False),
                ("10:00:06", "9.8", "10:00:08", False), ("10:00:04.998500", "9.8", "10:00:08", True),
                ("10:00:04.998501", "9.8", "10:00:08", False)):
            with self.subTest(stamp=stamp, price=price, receipt=receipt):
                db = self.db.with_name((stamp + receipt).replace(":", "") + price + ".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed(reentry=True)
                grant["signal_policy"]["levels"]["momentum"][A].update(
                    price_cny=10, invalid_below_cny=Decimal("9.9"))
                ingest_session(db, data, grant, now)
                original, = pending(db, now)
                late, at = tick(data, receipt, Decimal("10.4"))
                grant["calendar"]["phase"] = late["observations"][-1]["payload"]["phase"]
                late["observations"].append(dict(observed(stamp, value=Decimal(price)), received_time=ts(receipt)))
                ingest_session(db, late, grant, at)
                row = public_session(db, at, False)["rows"][0]
                signal, = row["intraday_signals"]
                self.assertEqual((row["price"], row["formal"], signal["signal_id"]), ("10.4", False, original["signal_id"]))
                self.assertEqual(signal["state"], "已撤回" if lost else "已过期")
                if lost:
                    event, = signal["changes"]
                    self.assertEqual((event["source_time"], datetime.fromisoformat(event["known_at"])), (ts(stamp), at))
                end = save_close(db)
                self.assertEqual(pending(db, end)[0]["change"], "收盘撤回" if lost else "收盘确认")

    def test_expiry_does_not_hide_late_conflicting_receipts_from_closing_review(self):
        # Synthetic timeline. A discrepancy in a peer at the ranking instant
        # invalidates the same evidence as one in the candidate itself.
        for case in ("candidate", "peer", "same", "later"):
            with self.subTest(case=case):
                db = self.db.with_name(case + ".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                grant["signal_policy"]["levels"]["momentum"][A].update(
                    price_cny=10, invalid_below_cny=Decimal("9.9"))
                ingest_session(db, data, grant, now)
                first, = pending(db, now)
                index = 0 if case == "candidate" else 1
                quote = data.pop("screen")["payload"]["quotes"]["items"][index]
                late = deepcopy(data["observations"][index])
                late["received_time"] = data["as_of"] = ts("10:00:06")
                detail = dict(name=quote["name"], volume=quote["volume_shares"], volume_unit="share",
                              amount=quote["amount_cny"], amount_unit="CNY", turnover_pct=quote["turnover_pct"])
                conflict = case in ("candidate", "peer")
                if conflict:
                    detail["amount"] += 1
                elif case == "later":
                    late["source_time"] = data["as_of"]
                    detail["volume"] += 100
                    detail["amount"] += quote["price_cny"] * 100
                late["payload"]["trade_detail"] = detail
                data["observations"].append(late)
                at = datetime.fromisoformat(data["as_of"])
                ingest_session(db, data, grant, at)
                old, = pending(db, at)
                self.assertEqual((old["state"], old["expires_at"]), ("已过期", first["expires_at"]))
                end = save_close(db)
                current, prior = pending(db, end)
                state = "收盘待核" if conflict else "收盘确认"
                self.assertEqual((current["signal_id"], current["version"], current["change"]),
                                 (first["signal_id"], 2, state))
                self.assertEqual((prior["price"], prior["expires_at"]), (first["price"], first["expires_at"]))
                signal, = public_reviews(db, end, False)[0]["rows"][0]["intraday_signals"]
                self.assertEqual((signal["state"], signal["formal"]), (state, False))
                if conflict:
                    self.assertIn("冲突", signal["reasons"][0])

    def test_low_opening_amount_blocks_even_with_a_rank_and_full_scope(self):
        data, grant, now = confirmed(opening=True)
        ingest_session(self.db, data, grant, now)
        row = public_session(self.db, now, False)["rows"][0]
        self.assertFalse(row["formal"])
        self.assertIn("成交额不足500万元", row["screens"][0]["confirmation"]["reasons"])
        self.assertEqual(pending(self.db, now), [])

    def test_current_batch_can_restrict_but_never_extend_review(self):
        for cause in ("market", "right", "absent", "clock", "quote", "risk", "new_size", "late_conflict"):
            with self.subTest(cause=cause):
                db = self.db.with_name(cause + ".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                ingest_session(db, data, grant, now)
                next_data, later = repeat(data, "10:00:01")
                end = ts("10:00:02")
                if cause == "market":
                    grant["market_roster"].update(known_at=ts("10:00:00"), valid_until=end)
                if cause == "right":
                    grant["valid_until"] = end
                if cause == "clock":
                    sample = next_data["clock_samples"][0]
                    next_data["clock_samples"].append(dict(sample, evidence_ref="later",
                        local_time=ts("10:00:00"), reference_time=ts("10:00:00.001"),
                        known_at=ts("10:00:01"), valid_until=end))
                if cause == "risk":
                    next_data["screen"]["payload"]["confirmation"]["valid_until"] = end
                if cause == "new_size":
                    p = next_data["screen"]["payload"]
                    p["max_items"] += 1
                    p["confirmation"]["securities"][A]["announcements"]["covered"] = False
                if cause in ("absent", "quote", "late_conflict"):
                    next_data, later = tick(data, "10:00:01", Decimal("10.4"))
                    if cause == "absent":
                        grant["market_roster"].update(entities=[A, B, "SH:stock:609998"], known_at=ts("10:00:00"))
                    if cause == "quote":
                        next_data["observations"][-1]["payload"]["valid_until"] = end
                    if cause == "late_conflict":
                        next_data["observations"].append(dict(observed("09:59:50"), received_time=ts("10:00:01")))
                ingest_session(db, next_data, grant, later)
                after = now + timedelta(seconds=3)
                self.assertFalse(public_session(db, after, False).get("formal"))
                self.assertIn(pending(db, after)[0]["state"], ("已过期", "暂停待核"))

    def test_mid_batch_drop_then_rally_is_not_erased_and_risk_still_reaches_owner(self):
        data, grant, now = confirmed(reentry=True)
        ingest_session(self.db, data, grant, now)
        bounced, instant = tick(data, "10:00:02", Decimal("10.4"))
        bounced["observations"].append(observed("10:00:01", value=10))
        ingest_session(self.db, bounced, grant, instant)
        item = pending(self.db, instant)[0]
        self.assertEqual((item["change"], item["price"]), ("已撤回", "10"))
        batch, rights = event_fixture(list_runs(self.db, instant)[0])
        instant += timedelta(seconds=1)
        ingest_events(self.db, batch, rights, instant)
        self.assertEqual(pending(self.db, instant)[0]["change"], "风险撤回")
        self.assertFalse(public_session(self.db, instant, False)["formal"])

    def test_distinct_matching_and_continuous_windows_keep_separate_originals(self):
        opening, grant, at = confirmed(opening=True)
        data, later_permission, now = confirmed()
        first = opening["screen"]["payload"]["opening"]["items"][0]
        for key in ("volume_shares", "amount_cny", "main_net_cny"):
            first[key] *= 100
        grant["signal_policy"]["levels"].update(later_permission["signal_policy"]["levels"])
        ingest_session(self.db, opening, grant, at)
        self.assertTrue(public_session(self.db, at, False)["formal"])
        data["screen"]["payload"]["quotes"]["items"][0]["open_cny"] = Decimal("10.2")
        data["observations"][:0] = opening["observations"]
        data["clock_samples"][:0] = opening["clock_samples"]
        later_permission["signal_policy"] = grant["signal_policy"]
        ingest_session(self.db, data, later_permission, now)
        old, new = public_session(self.db, now, False)["rows"][0]["intraday_signals"]
        self.assertEqual((old["state"], new["state"]), ("已过期", "有效"))
        self.assertNotEqual(old["signal_id"], new["signal_id"])
        self.assertEqual([s["state"] for s in pending(self.db, now)], ["待审核", "已过期"])
        backup(self.db, self.db.with_name("both.db"))

    def test_two_compatible_scans_share_one_opportunity_not_their_original_reasons(self):
        first, grant, instant, later = simultaneous()
        later, at = repeat(later, "10:00:01")
        ingest_session(self.db, first, grant, instant)
        bad = deepcopy(later)
        bad["screen"]["payload"]["quotes"]["items"][0]["turnover_pct"] += 1
        with self.assertRaisesRegex(ValueError, "同股同刻"):
            ingest_session(self.db, bad, grant, at)
        ingest_session(self.db, later, grant, at)
        row = public_session(self.db, at, False)["rows"][0]
        a, b = row["screens"]
        self.assertTrue(a["formal"] and b["formal"])
        self.assertEqual(a["signal_id"], b["signal_id"])
        self.assertNotEqual(a["first_reasons"], b["first_reasons"])
        notice, = pending(self.db, at)
        self.assertEqual((notice["signal_id"], notice["version"]), (a["signal_id"], 1))

    def test_verified_opening_continues_once_across_restart_and_reconciles_at_close(self):
        (opening, rights, at), (first, grant, now) = opening_to_preseal()
        ingest_session(self.db, opening, rights, at)
        db = self.db.with_name("after-open.db")
        backup(self.db, db)
        ingest_session(db, first, grant, now)
        view = public_session(db, now, False)
        old, active = view["rows"][0]["intraday_signals"]
        self.assertEqual((old["state"], active["state"]), ("已过期", "有效"))
        self.assertNotEqual(old["signal_id"], active["signal_id"])
        screen = view["rows"][0]["screens"][-1]
        self.assertEqual((screen["name"], screen["first_source_time"]), ("封板前哨", ts("09:59:50")))
        self.assertFalse(ingest_session(db, first, grant, now))
        self.assertNotIn("preseal_opening", json.dumps(view))
        second, instant = repeat(first, "10:00:01")
        reset = deepcopy(second)
        reset["screen"]["payload"]["start"] = "cold-continuous"
        with self.assertRaisesRegex(ValueError, "不可跨批或重置"):
            ingest_session(db, reset, grant, instant)
        resumed = self.db.with_name("after-first.db")
        backup(db, resumed)
        ingest_session(resumed, second, grant, instant)
        visible = public_session(resumed, instant, False)
        self.assertEqual(visible["screens"][-1]["count"], 0)
        self.assertEqual([n["state"] for n in pending(resumed, instant)], ["待审核", "已过期"])
        raw, ref, permit = opening_close(opening, [first, second])
        end = datetime.fromisoformat(ref["as_of"])
        for change in ("reset", "replace", "drop"):
            with self.subTest(change=change):
                bad = deepcopy(raw)
                market = bad["market"]
                if change == "reset":
                    market["preseal"]["payload"]["snapshots"]["start"] = "cold-continuous"
                elif change == "replace":
                    market["auction"]["payload"]["opening"]["items"][0]["main_pct"] = 0
                else:
                    market["preseal"]["payload"]["snapshots"]["scans"] = dict(
                        count=1, items=market["preseal"]["payload"]["snapshots"]["scans"]["items"][1:])
                with self.assertRaisesRegex(ValueError, "前哨|对账"):
                    save(resumed, analyze(bad, ref, end, permit), end)
        run = analyze(raw, ref, end, permit)
        save(resumed, run, end)
        owner = run["rows"][0]
        result = public_pools(resumed, end, False, owner["signal_id"], owner["snapshot_id"])
        pool = next(p for p in result["pools"] if p["name"] == "封板前哨")
        self.assertEqual((pool["state"], pool["warned_count"]), ("ready", 1))
        self.assertEqual([(e["kind"], e["at"]) for e in pool["triggers"]],
                         [("auction", ts("09:25:06")), ("surge", ts("10:00:00"))])
        self.assertEqual(pool["lifecycle"][0]["first_source_time"], ts("09:25:00"))

    def test_first_preseal_rejects_missing_stale_ambiguous_or_unrelated_opening(self):
        for case in ("bare-match", "no-prior", "late", "two-openings", "different-rights",
                     "limits", "different-match", "cold-reset", "late-trade"):
            with self.subTest(case=case):
                db = self.db.with_name(case + ".db")
                copy_test_db(self.base, db)
                (opening, rights, at), (data, grant, now) = opening_to_preseal()
                if case == "bare-match":
                    opening.pop("screen")
                elif case == "no-prior":
                    opening["screen"]["payload"]["prior_seals"] = None
                elif case == "late":
                    at += timedelta(seconds=10)
                elif case == "different-rights":
                    grant["evidence_ref"] += "-changed"
                elif case == "limits":
                    for authorization in (rights, grant):
                        del authorization["master"]["securities"][B]["limit_down_cny"]
                elif case == "different-match":
                    extra = deepcopy(data["observations"][0])
                    extra.update(source_time=ts("09:25:07"), received_time=ts("09:25:08"))
                    data["observations"].insert(2, extra)
                elif case == "cold-reset":
                    data["screen"]["payload"]["start"] = "cold-continuous"
                elif case == "late-trade":
                    now += timedelta(seconds=6)
                ingest_session(db, opening, rights, at)
                if case == "two-openings":
                    again, instant = repeat(opening, "09:25:07")
                    ingest_session(db, again, rights, instant)
                ingest_session(db, data, grant, now)
                view = public_session(db, now, False)
                self.assertIsNone(view["screens"][-1]["count"])
                self.assertFalse(view["formal"])
                self.assertFalse(any(n["state"] == "待审核" for n in pending(db, now)))

    def test_opening_does_not_bypass_cumulative_shares_current_risk_or_new_levels(self):
        for case in ("amount", "shares", "same-price", "blocked", "no-risk", "below"):
            with self.subTest(case=case):
                db = self.db.with_name(case + ".db")
                copy_test_db(self.base, db)
                (opening, rights, at), (data, grant, now) = opening_to_preseal()
                p = data["screen"]["payload"]
                quote = p["quotes"]["items"][0]
                if case == "amount":
                    quote["amount_cny"] = 200_000_100
                elif case == "shares":
                    quote.update(volume_shares=1_000_000, amount_cny=10_200_000)
                elif case == "same-price":
                    match = opening["observations"][0]
                    match["payload"]["price_cny_unadjusted"] = quote["price_cny"]
                    data["observations"][0] = deepcopy(match)
                    opening["screen"]["payload"]["opening"]["items"][0].update(
                        observation_id=_fingerprint(match), amount_cny=208_000_000,
                        volume_shares=20_000_000, main_net_cny=20_800_000)
                    quote.update(open_cny=quote["price_cny"], high_cny=quote["price_cny"],
                                 low_cny=quote["price_cny"], amount_cny=208_000_000)
                elif case == "blocked":
                    p["confirmation"]["market_risk"]["blocked"] = True
                elif case == "no-risk":
                    p.pop("confirmation")
                else:
                    for authorization in (rights, grant):
                        authorization["signal_policy"]["levels"]["preseal"][A]["volume_shares"] += 1
                ingest_session(db, opening, rights, at)
                if case in ("amount", "shares", "same-price"):
                    with self.assertRaisesRegex(ValueError, "精确股数"):
                        ingest_session(db, data, grant, now)
                    continue
                ingest_session(db, data, grant, now)
                view = public_session(db, now, False)
                self.assertEqual(view["screens"][-1]["order"], [A])
                expected = {"blocked": "blocked", "no-risk": "observe", "below": "no_match"}
                self.assertEqual(view["rows"][0]["screens"][-1]["confirmation"]["status"], expected[case])
                self.assertFalse(view["formal"])
                changes = [n["change"] for n in pending(db, now) if n["state"] == "待审核"]
                self.assertEqual(changes, ["风险撤回"] if case == "blocked" else [])

    def test_preseal_cannot_rebind_opening_after_first_frame(self):
        (opening, rights, at), (first, grant, now) = opening_to_preseal()
        ingest_session(self.db, opening, rights, at)
        ingest_session(self.db, first, grant, now)
        for case in ("rights", "matched"):
            with self.subTest(case=case):
                db = self.db.with_name(case + ".db")
                backup(self.db, db)
                later, instant = repeat(first, "10:00:01")
                permission = deepcopy(grant)
                if case == "rights":
                    permission["evidence_ref"] += "-changed"
                else:
                    extra = deepcopy(later["observations"][0])
                    extra.update(source_time=ts("09:25:07"), received_time=ts("09:25:08"))
                    later["observations"].append(extra)
                ingest_session(db, later, permission, instant)
                view = public_session(db, instant, False)
                self.assertIsNone(view["screens"][-1]["count"])
                self.assertFalse(view["formal"])
                self.assertEqual(pending(db, instant)[0]["state"], "暂停待核")

    def test_independent_clearance_cannot_rewrite_an_opening_veto_at_close(self):
        (opening, rights, at), (first, grant, now) = opening_to_preseal()
        opening["screen"]["payload"]["confirmation"]["market_risk"]["blocked"] = True
        ingest_session(self.db, opening, rights, at)
        self.assertFalse(public_session(self.db, at, False)["formal"])
        ingest_session(self.db, first, grant, now)
        # A new trade and a fresh risk decision allow only the later signal.
        signal, = public_session(self.db, now, False)["rows"][0]["intraday_signals"]
        self.assertEqual((signal["phase"], signal["state"]), ("上午连续竞价", "有效"))
        raw, ref, permit = opening_close(opening, [first])
        end = datetime.fromisoformat(ref["as_of"])
        run = analyze(raw, ref, end, permit)
        save(self.db, run, end)
        owner = run["rows"][0]
        result = public_pools(self.db, end, False, owner["signal_id"], owner["snapshot_id"])
        pool = next(p for p in result["pools"] if p["name"] == "封板前哨")
        self.assertEqual(pool["lifecycle"][0]["revoked_at"], ts("09:25:06"))
        self.assertIn("市场硬风险", pool["lifecycle"][0]["reason"])
        self.assertIn(A, pool["risk_veto"])
        self.assertFalse(pool["members"])

    def test_preseal_requires_local_verification_strictly_before_the_first_seal(self):
        # Scan at :00, next sample sees the seal at :02 but arrives at :04.
        # The closing board can also prove the sample was already a re-seal.
        for delay, earlier, expected in ((1, False, 1), (2, False, 0), (3, False, 0), (1, True, 0)):
            with self.subTest(delay=delay, earlier=earlier):
                db = self.db.with_name(f"timing-{delay}-{earlier}.db")
                copy_test_db(self.base, db)
                first, grant, at = preseal_frame()
                checked = at + timedelta(seconds=delay)
                ingest_session(db, first, grant, checked)
                second, instant = repeat(first, "10:00:04")
                trade = dict(observed("10:00:02", value=11), received_time=ts("10:00:04"))
                second["observations"].append(trade)
                p = second["screen"]["payload"]
                p["start"] = "continue"
                p["confirmation"]["securities"][A]["source_time"] = trade["source_time"]
                p["quotes"]["items"][0].update(source_time=trade["source_time"], received_time=trade["received_time"],
                    price_cny=11, high_cny=11, pct=10, seal_shares=5_000_000, amount_cny=211_000_000,
                    volume_shares=21_000_000, observation_id=_fingerprint(trade))
                ingest_session(db, second, grant, instant)
                if earlier:
                    last = observed("15:00:00", "close", 11)
                    board = dict(first_at=ts("09:59:55"), last_at=ts("10:00:02"), breaks=1, sealed=True,
                                 seal_shares=5_000_000, previous_streak=0, sector_streak=1, amount_cny=300_000_000)
                    last["payload"].update(board=board, reference_close_cny=10, valid_until=ts("16:00:00"))
                    close = dict(second, as_of=ts("15:02:00"), observations=second["observations"] + [last])
                    close.pop("screen")
                    grant["calendar"]["phase"] = "收盘及盘后"
                    ingest_session(db, close, grant, datetime.fromisoformat(close["as_of"]))
                raw, ref, permit = preseal_close([first, second])
                end = datetime.fromisoformat(ref["as_of"])
                run = analyze(raw, ref, end, permit)
                save(db, run, end)
                row = run["rows"][0]
                result = public_pools(db, end, False, row["signal_id"], row["snapshot_id"])
                pool = next(p for p in result["pools"] if p["name"] == "封板前哨")
                entry, = pool["lifecycle"]
                event = next(e for e in pool["triggers"] if e["kind"] == "surge")
                self.assertEqual(pool["warned_count"], expected)
                self.assertEqual(entry["first_seal_at"], ts("09:59:55" if earlier else "10:00:02"))
                self.assertEqual((entry["first_source_time"], event["at"]), (ts("09:59:50"), ts("10:00:00")))
                self.assertEqual(entry["first_at"], event["known_at"])
                self.assertEqual(datetime.fromisoformat(entry["first_at"]), checked)

    def test_preseal_close_keeps_the_in_session_exit_even_if_a_later_frame_vetoes(self):
        first, grant, at = preseal_frame()
        ingest_session(self.db, first, grant, at)
        lower, lost = tick(first, "10:00:01", 10)
        ingest_session(self.db, lower, grant, lost)
        for risk in (False, True):
            with self.subTest(later_veto=risk):
                db = self.db.with_name(f"exit-{risk}.db")
                backup(self.db, db)
                frames = [first]
                if risk:
                    later, seen = repeat(first, "10:00:02")
                    later["observations"] = lower["observations"]
                    p = later["screen"]["payload"]
                    p["start"] = "continue"
                    q = p["quotes"]["items"][0]
                    q.update(price_cny=10, pct=0, source_time=ts("10:00:01"), received_time=ts("10:00:01"),
                             observation_id=_fingerprint(lower["observations"][-1]))
                    q["volume_shares"] += 1
                    q["amount_cny"] += 10
                    p["confirmation"]["securities"][A]["source_time"] = ts("10:00:01")
                    p["confirmation"]["market_risk"]["blocked"] = True
                    ingest_session(db, later, grant, seen)
                    frames.append(later)
                raw, ref, permit = preseal_close(frames)
                end = datetime.fromisoformat(ref["as_of"])
                run = analyze(raw, ref, end, permit)
                save(db, run, end)
                row = run["rows"][0]
                result = public_pools(db, end, False, row["signal_id"], row["snapshot_id"])
                pool = next(p for p in result["pools"] if p["name"] == "封板前哨")
                record, = pool["lifecycle"]
                self.assertEqual(datetime.fromisoformat(record["revoked_at"]), lost)
                self.assertIn("10 元", record["reason"])
                if risk:
                    self.assertIn("市场硬风险", record["reason"])
                self.assertFalse(pool["members"])
                self.assertEqual(result["rows"][0]["intraday_signals"][0]["state"], "收盘撤回")

    def test_original_preseal_frames_cannot_be_replaced_and_preserve_veto_on_close(self):
        first, grant, at = preseal_frame()
        ingest_session(self.db, first, grant, at)
        second, at = repeat(first, "10:00:01")
        second["screen"]["payload"]["start"] = "continue"
        second["screen"]["payload"]["confirmation"]["market_risk"]["blocked"] = True
        ingest_session(self.db, second, grant, at)
        third, at = repeat(second, "10:00:02")
        p = third["screen"]["payload"]
        trade = observed("10:00:02", value=11)
        third["observations"].append(trade)
        p["confirmation"]["securities"][A]["source_time"] = ts("10:00:02")
        p["quotes"]["items"][0].update(source_time=ts("10:00:02"), received_time=ts("10:00:02"),
            price_cny=11, high_cny=11, pct=10, seal_shares=5_000_000, amount_cny=211_000_000,
            volume_shares=21_000_000, observation_id=_fingerprint(trade))
        ingest_session(self.db, third, grant, at)
        self.assertEqual(public_session(self.db, at, False)["screens"][0]["count"], 0)
        raw, ref, permit = preseal_close([first, second, third])
        end = datetime.fromisoformat(ref["as_of"])
        for change in ("drop", "backfill", "replace", "speed"):
            with self.subTest(change=change):
                bad = deepcopy(raw)
                payload = bad["market"]["preseal"]["payload"]
                scans = payload["snapshots"]["scans"]
                if change == "drop":
                    scans["items"].pop(1)
                    scans["count"] -= 1
                elif change == "backfill":
                    scans["items"].append(dict(scans["items"][-1], captured_at=ts("10:00:03")))
                    scans["count"] += 1
                elif change == "replace":
                    del payload["snapshots"]
                    payload["events"] = dict(count=0, items=[])
                else:
                    scans["items"][0]["quotes"]["items"][0]["speed_pct"] = 0
                with self.assertRaisesRegex(ValueError, "前哨"):
                    save(self.db, analyze(bad, ref, end, permit), end)
        run = analyze(raw, ref, end, permit)
        save(self.db, run, end)
        owner = run["rows"][0]
        result = public_pools(self.db, end, False, owner["signal_id"], owner["snapshot_id"])
        pool = next(p for p in result["pools"] if p["name"] == "封板前哨")
        self.assertEqual((pool["state"], pool["warned_count"], pool["members"]), ("ready", 1, []))
        self.assertEqual(pool["lifecycle"][0]["revoked_at"], ts("10:00:01"))
        self.assertFalse(pool["inactive"][0]["active"])
        notices = pending(self.db, end)
        self.assertEqual([n["change"] for n in notices], ["收盘撤回", "风险撤回", "有效"])
        self.assertEqual(len({n["signal_id"] for n in notices}), 1)
        self.assertEqual(result["rows"][0]["intraday_signals"][0]["signal_id"], notices[0]["signal_id"])
        backup(self.db, self.db.with_name("closed.db"))


    def test_supporting_quote_and_renewed_risk_coverage_also_have_deadlines(self):
        for case in ("dependency", "gap", "stale", "wrong_time", "clock", "legacy"):
            with self.subTest(case=case):
                db = self.db.with_name(case + ".db")
                copy_test_db(self.base, db)
                data, grant, now = preseal_frame() if case != "legacy" else confirmed()
                p = data["screen"]["payload"]
                if case == "clock":
                    p["confirmation"]["source"] = grant["clock_policy"]["source"]
                    with self.assertRaisesRegex(ValueError, "独立"):
                        ingest_session(db, data, grant, now)
                    continue
                if case == "legacy":
                    legacy = screen_fixture()[0]["screen"]["payload"]
                    p.update(stages=legacy["stages"], candidates=legacy["candidates"])
                if case == "dependency":
                    other = data["observations"][1]
                    other.update(source_time=ts("09:59:45"))
                    p["quotes"]["items"][1].update(source_time=other["source_time"],
                                                    observation_id=_fingerprint(other))
                ingest_session(db, data, grant, now)
                if case in ("dependency", "legacy"):
                    self.assertEqual(pending(db, now), [])
                    self.assertFalse(public_session(db, now, False)["formal"])
                    continue
                self.assertTrue(public_session(db, now, False)["formal"])
                second, at = repeat(data, "10:00:01")
                p = second["screen"]["payload"]
                p["start"] = "continue"
                risk = p["confirmation"]
                if case == "gap":
                    risk["securities"][A]["announcements"]["covered"] = False
                if case == "wrong_time":
                    risk["securities"][A]["source_time"] = ts("09:59:45")
                    with self.assertRaisesRegex(ValueError, "时点不符"):
                        ingest_session(db, second, grant, at)
                    continue
                if case == "stale":
                    risk["valid_until"] = ts("10:00:01.002")
                ingest_session(db, second, grant, at)
                later = at + timedelta(seconds=1)
                self.assertFalse(public_session(db, later, False)["formal"])
                self.assertEqual(pending(db, later)[0]["state"], "已过期" if case == "stale" else "暂停待核")

    def test_clearing_the_same_print_does_not_erase_a_veto_and_sector_is_shared(self):
        for case in ("sector", "stock", "market", "score", "missing"):
            with self.subTest(case=case):
                db = self.db.with_name(case + ".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed(True)
                p = data["screen"]["payload"]
                for field in ("volume_shares", "amount_cny", "main_net_cny"):
                    p["opening"]["items"][0][field] *= 100
                clear, later = repeat(data, "09:26:01")
                sec = p["confirmation"]["securities"]
                sec[B] = dict(deepcopy(sec[A]), entity_id=B)
                if case == "missing":
                    sec[A]["announcements"]["covered"] = False
                elif case == "sector":
                    sec[B]["sector_risk"]["blocked"] = True
                elif case == "market":
                    p["confirmation"]["market_risk"]["blocked"] = True
                else:
                    sec[B if case == "stock" else A]["riskScore"] = 85
                ingest_session(db, data, grant, now)
                self.assertEqual(public_session(db, now, False)["formal"], case == "stock")
                clear["screen"]["payload"]["confirmation"]["known_at"] = p["confirmation"]["known_at"]
                ingest_session(db, clear, grant, later)
                self.assertEqual(len(pending(db, later)), int(case == "stock"))

    def test_later_market_or_sector_veto_even_if_a_new_batch_omits_the_earlier_stock(self):
        for cause in ("market", "sector", "scope"):
            with self.subTest(cause=cause):
                db = self.db.with_name(cause + ".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed(True)
                q = data["screen"]["payload"]["opening"]["items"][0]
                for field in ("volume_shares", "amount_cny", "main_net_cny"):
                    q[field] *= 100
                ingest_session(db, data, grant, now)
                next_data, later = repeat(data, "09:26:01")
                risk = next_data["screen"]["payload"]["confirmation"]
                if cause == "market":
                    risk["market_risk"]["blocked"] = True
                if cause == "sector":
                    risk["securities"][A]["sector_risk"]["blocked"] = True
                second, permission = json.loads(
                    _canonical([next_data, grant]).replace(A, "SH:stock:609998").replace(BATCH, "other-batch"),
                    parse_float=Decimal)
                for q, original in zip(second["screen"]["payload"]["opening"]["items"], second["observations"]):
                    q["observation_id"] = _fingerprint(original)
                ingest_session(db, second, permission, later)
                latest = next(n for n in pending(db, later) if n["entity_id"] == A)
                self.assertEqual(latest["change"], "暂停待核" if cause == "scope" else "风险撤回")
                backup(db, db.with_suffix(".backup"))

    def test_suspension_never_fakes_full_quote_coverage_or_keeps_a_contradicted_hit(self):
        data, grant, now = confirmed()
        suspended = "SH:stock:609998"
        master = grant["master"]["securities"]
        master[suspended] = dict(master[B], trade_status="suspended", tradable=False)
        master[B]["is_st"] = True
        grant["market_roster"]["entities"].append(suspended)
        data["screen"]["payload"]["universe_count"] = 3
        ingest_session(self.db, data, grant, now)
        view = public_session(self.db, now, False)
        self.assertFalse(view["coverage"]["market"]["covered_10m"])
        self.assertEqual(view["screens"][0]["excluded_suspended"], 1)
        warning = next(r for r in view["rows"] if r["entity_id"] == B)
        self.assertEqual(warning["status"], "风险拦截")
        self.assertFalse(warning["formal"] or warning["timely"])
        self.assertTrue(view["formal"])
        raw, ref, rights = close_inputs()
        rights["master"]["securities"][A].update(trade_status="suspended", tradable=False)
        del ref["closes"][A], ref["reference_closes"][A]
        del raw["observations"][0], raw["evidence"][0]
        raw["market"]["breadth"]["payload"].update(qualified_observed=1, qualified_flat=1)
        end = datetime.fromisoformat(ref["as_of"])
        run = analyze(raw, ref, end, rights)
        save(self.db, run, end)
        current, first = pending(self.db, end)
        self.assertEqual(current["change"], "收盘撤回")
        self.assertIn("停牌", current["reasons"][0])
        self.assertEqual(first["signal_id"], current["signal_id"])
        backup(self.db, self.db.with_name("exclusion.db"))

    def test_close_momentum_reuses_intraday_outcome_without_overwriting_the_daily_decision(self):
        for condition in ("veto", "price", "gap", "confirmed"):
            with self.subTest(condition=condition):
                db = self.db.with_name(condition + ".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                packet = data["screen"]
                p = packet["payload"]
                p["quotes"]["items"][0]["open_cny"] = Decimal("10.2")
                if condition == "veto":
                    p["confirmation"]["securities"][A]["riskScore"] = 85
                elif condition == "gap":
                    p["confirmation"]["securities"][A]["announcements"]["covered"] = False
                elif condition == "confirmed":
                    grant["signal_policy"]["levels"]["momentum"][A].update(
                        price_cny=10, invalid_below_cny=Decimal("9.9"))
                ingest_session(db, data, grant, now)
                if condition == "price":
                    next_data, later = tick(data, "10:00:01", 10)
                    ingest_session(db, next_data, grant, later)
                daily, ref, permission = close_inputs()
                end = datetime.fromisoformat(ref["as_of"])
                for key in ("kind", "valid_until", "confirmation"):
                    p.pop(key)
                for q in p["quotes"]["items"]:
                    q.pop("observation_id")
                p.update(mode="daily", upstream="unit-partition", current_seals=dict(count=0, items=[]),
                         known_at=ref["as_of"])
                packet.update(source_time=ref["as_of"], received_time=ref["as_of"], source="unit-bars")
                daily["market"]["momentum"] = packet
                run = analyze(daily, ref, end, permission)
                with patch("tianshu.momentum.momentum_ranking", side_effect=AssertionError):
                    save(db, run, end)
                daily_row = run["rows"][0]
                self.assertEqual(daily_row["status"], "eligible")
                result = public_pools(db, end, False, daily_row["signal_id"], daily_row["snapshot_id"])
                pool = next(p for p in result["pools"] if p["name"] == "盘中动量")
                self.assertEqual(pool["state"], "ready")
                members = {i["entity_id"]: i for i in pool["members"]}
                if condition in ("veto", "price"):
                    self.assertNotIn(A, members)
                    self.assertIn(A, [i["entity_id"] for i in pool["inactive"]])
                else:
                    self.assertEqual(members[A]["active"], condition == "confirmed")
                self.assertFalse(members[B]["active"])
                self.assertFalse(any(i["formal"] for i in members.values()))

    def test_late_valid_dip_or_correction_revises_the_signal_not_the_display_price(self):
        from tests.test_refresh import Clock, controls
        from tianshu.refresh import refresh_source

        for stamp, status in (("10:00:00", "已撤回"), ("09:59:50", "暂停待核")):
            with self.subTest(stamp=stamp):
                db = self.db.with_name(status+".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                data["focus"] = []
                ingest_session(db, data, grant, now)
                later, instant = tick(data, "10:00:01", Decimal("10.5"))
                ingest_session(db, later, grant, instant)
                clock, policy = Clock(), controls()
                del policy["fallback"]

                def late(route, keys):
                    self.assertEqual(keys, [A])
                    return [dict(observed(stamp, value=10), received_time=clock().isoformat())]

                result = refresh_source(db, policy, late, clock=clock,
                                        events=[observed("10:00:02", "move", "新异动")])
                view = public_session(db, clock(), False)
                self.assertEqual((view["formal"], view["rows"][0]["price"]), (False, "10.5"))
                self.assertEqual((result["corrections"], result["circuits"]["primary"]["consecutive"]), (1, 1))
                self.assertEqual(pending(db, clock())[0]["change"], status)
                backup(db, db.with_suffix(".copy"))

    def test_late_peer_totals_match_direct_ingestion_and_never_replace_latest_price(self):
        from tests.test_refresh import Clock, controls
        from tianshu.refresh import refresh_source

        for stamp, volume, amount, valid in (("10:00:00", 10000, 100100, False),
                                             ("09:59:49", 21000000, 210000100, False),
                                             ("10:00:00", 21000000, 210000100, True)):
            with self.subTest(stamp=stamp, amount=amount):
                db = self.db.with_name(str(amount)+str(valid)+".db")
                copy = db.with_suffix(".copy")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                data["refresh"]["limits"].update(focus=0, market=0)
                ingest_session(db, data, grant, now)
                data.pop("screen")
                data["as_of"] = ts("10:00:01")
                peer = dict(data["observations"][1], source_time=data["as_of"], received_time=data["as_of"])
                data["observations"].append(peer)
                ingest_session(db, data, grant, datetime.fromisoformat(data["as_of"]))
                backup(db, copy)
                move = observed("10:00:02", "move", "合成异动")
                move["entity_id"] = move["payload"]["entity_id"] = B
                late = dict(deepcopy(peer), source_time=ts(stamp))
                late["payload"]["trade_detail"] = dict(name="合成1", volume=volume, volume_unit="share",
                    amount=amount, amount_unit="CNY", turnover_pct=3, low_cny=10, high_cny=Decimal("10.5"), open_cny=10)
                clock, policy = Clock(), controls()
                del policy["fallback"]

                def fetch(route, keys):
                    self.assertEqual((route, keys), ("primary", [B]))
                    late["received_time"] = clock().isoformat()
                    return [late]

                result = refresh_source(db, policy, fetch, clock=clock, events=[move])
                self.assertEqual(result["corrections"], 1)
                data["observations"].extend([move, late])
                data["as_of"] = clock().isoformat()
                ingest_session(copy, data, grant, clock())
                for path in (db, copy):
                    view = public_session(path, clock(), False)
                    self.assertEqual(view["rows"][1]["source_time"], ts("10:00:01"))
                    self.assertEqual(view["formal"], valid)
                    self.assertEqual(pending(path, clock())[0]["state"], "待审核" if valid else "暂停待核")

    def test_corrected_peer_rechecks_the_whole_trigger_once_without_reranking(self):
        for original in (confirmed, preseal_frame):
            for case in ("price", "identity", "turnover", "amount", "same", "new"):
                with self.subTest(strategy=original.__name__, case=case):
                    db = self.db.with_name(original.__name__+case+".db")
                    copy_test_db(self.base, db)
                    data, grant, now = original()
                    ingest_session(db, data, grant, now)
                    other = deepcopy(data["observations"][1])
                    q = data.pop("screen")["payload"]["quotes"]["items"][1]
                    original_amount = q["amount_cny"]
                    detail = dict(name="合成1", volume=q["volume_shares"], volume_unit="share",
                                  amount=original_amount, amount_unit="CNY", turnover_pct=q["turnover_pct"])
                    if case in ("price", "new"):
                        other["payload"]["price_cny_unadjusted"] = Decimal("10.31")
                        if case == "new":
                            other["source_time"] = ts("10:00:01")
                            detail.update(volume=detail["volume"]+100, amount=original_amount+1031)
                    if case == "amount":
                        detail["amount"] += 1
                    if case == "turnover":
                        detail["turnover_pct"] += 1
                    if case == "identity":
                        detail["name"] = "*ST合成1"
                    other["payload"]["trade_detail"] = detail
                    other["received_time"] = data["as_of"] = ts("10:00:01")
                    data["observations"].append(other)
                    instant = datetime.fromisoformat(data["as_of"])
                    ingest_session(db, data, grant, instant)
                    valid = case in ("same", "new")
                    self.assertEqual(public_session(db, instant, False)["formal"], valid)
                    self.assertEqual(pending(db, instant)[0]["state"], "待审核" if valid else "暂停待核")

    def test_risk_arriving_behind_a_price_uses_the_receipts_available_at_original_scan(self):
        from tests.test_refresh import Clock, controls
        from tianshu.refresh import refresh_source

        for case in ("market", "sector", "stock", "other_stock", "wrong_id", "clear"):
            with self.subTest(case=case):
                db = self.db.with_name(case+".db")
                copy_test_db(self.base, db)
                data, grant, now = confirmed()
                data["refresh"]["limits"].update(event=0, market=0, focus=0)
                ingest_session(db, data, grant, now)
                delayed = repeat(data, "10:00:00.5")[0]["screen"]
                delayed["received_time"] = delayed["payload"]["known_at"] = ts("10:00:02")
                risk = delayed["payload"]["confirmation"]
                if case == "market":
                    risk["market_risk"]["blocked"] = True
                elif case == "sector":
                    risk["securities"][A]["sector_risk"]["blocked"] = True
                elif case == "other_stock":
                    risk["securities"][B] = dict(risk["securities"][A], entity_id=B, riskScore=90)
                elif case != "clear":
                    risk["securities"][A]["riskScore"] = 90
                if case == "wrong_id":
                    delayed["payload"]["quotes"]["items"][0]["observation_id"] = "wrong"
                later, instant = tick(data, "10:00:01", Decimal("10.5"))
                ingest_session(db, later, grant, instant)
                clock = Clock()
                result = refresh_source(db, controls(), lambda *_: self.fail("unexpected request"),
                                        clock=clock, events=[delayed])
                view = public_session(db, clock(), False)
                denied = case in ("wrong_id", "clear")
                self.assertEqual((result["screens"], result["rejected"]), (int(not denied), int(denied)))
                self.assertEqual((view["formal"], view["rows"][0]["price"]), (denied, "10.5"))
                if not denied:
                    expected = "暂停待核" if case == "other_stock" else "风险撤回"
                    self.assertEqual(pending(db, clock())[0]["change"], expected)

    def test_opening_peer_correction_pauses_the_same_ranking(self):
        data, grant, now = confirmed(opening=True)
        q = data["screen"]["payload"]["opening"]["items"][0]
        for field in ("volume_shares", "amount_cny", "main_net_cny"):
            q[field] *= 100
        ingest_session(self.db, data, grant, now)
        self.assertTrue(public_session(self.db, now, False)["formal"])
        data.pop("screen")
        peer = deepcopy(data["observations"][1])
        peer["payload"]["price_cny_unadjusted"] = Decimal("10.05")
        data["as_of"] = peer["received_time"] = ts("09:26:01")
        data["observations"].append(peer)
        later = datetime.fromisoformat(data["as_of"])
        ingest_session(self.db, data, grant, later)
        self.assertFalse(public_session(self.db, later, False)["formal"])
        self.assertEqual(pending(self.db, later)[0]["change"], "暂停待核")
