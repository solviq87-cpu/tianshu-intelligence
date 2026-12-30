"""Synthetic raw bars only. Neither a movement report nor an alert is supplied."""
from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.test_pool_input import record, project, DAY
from tests.test_session import session_fixture, packet, A, ts
from tianshu.archive import backup, save
from tianshu.pipeline import analyze
from tianshu.pool_archive import public_pools
from tianshu.pools import project_pools
from tianshu.review import public_reviews
from tianshu.session_store import ingest_session, public_session
from tianshu.facts import _previous
from tianshu.movement import closing_move
from tianshu.session import analyze_session


def example(code, price, name="样本", cap=4_000_000_000):
    rows = [dict(close=x, volume=100, trade_date=str(i)) for i, x in enumerate((10, 11, 12, price))]
    return closing_move(dict(name=name, entity_id=code), rows, cap, dict(tradable=True, is_st=False))


class Movements(TestCase):
    def test_original_threshold_and_filters(self):
        for code, near, top in (("SH:stock:600011", 116, 120), ("SZ:stock:300012", 124, 130),
                                ("SH:stock:688013", 124, 130), ("BJ:stock:920014", 132, 140)):
            self.assertFalse(example(code, (near-1)/10))
            # The source computes (11.6 - 10) / 10 * 100 just below 16.
            if near == 116:
                self.assertFalse(example(code, 11.6))
            self.assertEqual(example(code, (near+1)/10)["stage"], "near")
            self.assertEqual(example(code, top/10)["stage"], "top")
            self.assertFalse(example(code, top/10, name="*ST样本"))
            self.assertFalse(example(code, top/10, cap=3999999999))
            self.assertIsNone(example(code, top/10, cap=None))

    def test_no_external_move_or_board_required_and_no_crossing_a_break(self):
        with TemporaryDirectory() as root:
            db = Path(root) / "research.sqlite"
            days = [DAY]
            for _ in range(4):
                days.insert(0, _previous(days[0]))
            for i, (day, p, c) in enumerate(zip(days, (10,10,11,12,10), (10,11,12,12,10))):
                data, ref, permit = record(day)
                q, ev = data["observations"][0], data["evidence"][0]
                entity = q["entity_id"]
                q["payload"].update(close_cny_unadjusted=c, reference_close_cny=p)
                ref["closes"][entity], ref["reference_closes"][entity] = c, p
                low, high = Decimal(".9")*p, Decimal("1.1")*p
                ev["amount"] = (p + high + low + c) * 250_000
                ev["bar"]["payload"].update(open=p, high=high, low=low, close=c, upper_limit=high, lower_limit=low)
                if c > p:
                    data["market"]["breadth"]["payload"].update(qualified_up=1, qualified_flat=0)
                view = project(db, (data, ref, permit))
                move = next(v for v in view["pools"] if v["name"] == "异动轨迹")
                if i != 3:
                    self.assertEqual(move["state"], "missing")
                    self.assertFalse(move["members"])
                else:
                    item, = move["members"]
                    self.assertEqual(item["movement"], dict(gain_pct="20.00", threshold=20, stage="top",
                                     start_date=days[0], end_date=days[3]))
                    self.assertFalse(item["formal"])

    def test_late_old_entry_does_not_reopen_focus_speed_measurement(self):
        data, permit, now = session_fixture()
        data.update(focus=[], suspected=[], observations=[
            packet(A, "09:58:00", "focus_in", "加入", receipt="09:59:30"),
            packet(A, "09:59:00", "focus_out", "移出"),
            packet(A, "09:59:46", "trade", 100), packet(A, "09:59:52", "trade", 101)])
        row = next(r for r in analyze_session(data, permit, now)["rows"] if r["entity_id"] == A)
        self.assertFalse(row["focus"])
        self.assertNotIn("intervals_ms", row)

    def test_focus_exit_reentry_and_expiry_survive_close_and_restore(self):
        from tests.test_pool_archive import pool_fixture
        now = datetime.now(timezone.utc)
        root = Path(self.enterContext(TemporaryDirectory()))
        for case, final in (("exit", "已退出"), ("reentry", "跟踪中"), ("expiry", "已失效")):
            with self.subTest(case=case):
                db = root / case
                data, ref, grant, tape, rights = pool_fixture()
                events = [packet(A, "10:02:00", "focus_out", "合成撤离")]
                if case != "exit":
                    events.append(packet(A, "10:03:00", "focus_in", "再次跟踪",
                                         end="10:04:00" if case == "expiry" else "15:10:00"))
                tape["observations"].extend(json.loads(json.dumps(events).replace("synthetic-", "unit-")))
                ingest_session(db, tape, rights, now)
                run = analyze(data, ref, now, grant)
                save(db, run, now)
                restored = db.with_suffix(".copy")
                backup(db, restored)
                session = public_session(restored, now, False)
                item = next(r for r in session["rows"] if r["entity_id"] == A)
                states = [e["focus_state"] for e in item["events"] if e["kind"] != "move"]
                self.assertEqual(states, ["已被后续变更取代"] * len(events) + [final])
                row, = run["rows"]
                view = public_pools(restored, now, False, row["signal_id"], row["snapshot_id"])
                pool = next(p for p in view["pools"] if p["name"] == "重点跟踪")
                self.assertEqual(len(pool["members"]), int(case == "reentry"))
                member, = pool["members"] or pool["inactive"]
                self.assertFalse(member["formal"])
                if case != "reentry":
                    self.assertFalse(member["active"])
                report, = public_reviews(restored, now, False)
                trace = report["rows"][0]["focus_changes"]
                self.assertEqual(member["reasons"][:len(trace)], trace)
                self.assertIn("09:35:00 加入重点", trace[0])
                self.assertIn("10:02:00 退出重点 · 合成撤离", trace[1])
                self.assertIn(final, trace[-1])

    def test_raw_scan_keeps_personal_changes_without_changing_scan_members(self):
        from tests.test_scan_raw import sample, at
        run, market, history = sample()
        stock = run["rows"][-1]
        transitions = [dict(kind=k, source_time=at(t), reason=k, active=True, valid_until=at("16:05"))
                       for k, t in (("focus_in", "09:50"), ("focus_out", "10:20"))]
        tape = run | {"rows": [dict(stock, events=transitions, focus=False, kind="trade")]}
        def focus(session):
            groups = project_pools(run, session=session, market=market, histories=history,
                                   previous_day=_previous(run["trade_date"]))
            return next(p for p in groups if p["name"] == "重点跟踪")
        original, actual = focus(None), focus(tape)
        record, = actual.pop("session_focus")
        self.assertFalse(record["active"] or record["formal"])
        self.assertIn("已退出", record["reasons"][-1])
        self.assertEqual(actual, original)
