"""Synthetic raw bars only. Neither a movement report nor an alert is supplied."""
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.test_pool_input import record, project, DAY
from tests.test_session import session_fixture, packet, A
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
                ev["amount"] = c * 1_000_000
                low, high = Decimal(".9")*p, Decimal("1.1")*p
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
