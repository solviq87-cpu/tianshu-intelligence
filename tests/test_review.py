"""Isolated, fictional close reviews. No data provider or notification channel."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tianshu.archive import backup, save
from tianshu.pipeline import analyze
from tianshu.review import _snapshot, check_reviews, public_reviews
from tests.test_market import market_fixture
from tests.test_workbench import AS_OF, breadth_fixture, fixture


def with_next(mode="daily"):
    data, ref, permit = fixture(mode, day="2026-09-30")
    scope = permit["trade_date"]
    now = datetime.fromisoformat(ref["as_of"])
    stock, = data["evidence"]
    days = [dict(trade_date=f"2026-10-{n:02d}", is_open=n == 8) for n in range(1, 9)]
    item = dict(trade_date=days[-1]["trade_date"], name=stock["name"], tradable=True, is_st=False)
    permit["sources"] += ["unit-schedule", "unit-roster"]
    data["market"]["next_session"] = dict(
        schema_version=0, quality="available", source="unit-schedule", source_time=ref["session_close"],
        received_time=ref["as_of"], entity_id="CN:market:A", payload=dict(
            entity_id="CN:market:A", trade_date=scope, batch_id=ref["batch_id"], upstream="unit-roster",
            evidence_ref="private-next-marker", known_at=ref["as_of"], calendar=days,
            securities={stock["entity_id"]: item}))
    return data, ref, permit, now


class ReviewTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "review.sqlite"

    def test_next_open_after_holiday_stays_frozen_on_expiry_and_restore(self):
        data, ref, permit, now = with_next()
        run = analyze(data, ref, now, permit)
        save(self.db, run, now)
        first, = public_reviews(self.db, now, False)
        row, = first["rows"]
        self.assertEqual((first["state"], first["next_date"], row["candidate"], first["expired"]),
                         ("已冻结", "2026-10-08", True, False))
        self.assertEqual((first["next_source"], first["next_known_at"]), ("unit-schedule", ref["as_of"]))
        self.assertEqual(row["signal_id"], run["rows"][0]["signal_id"])
        self.assertNotIn("private-", json.dumps(first))
        self.assertEqual(public_reviews(self.db, now, True), [])
        self.assertEqual(public_reviews(self.db, now - timedelta(seconds=1), False), [])
        later = now + timedelta(hours=1)
        save(self.db, run, later)
        self.assertEqual(public_reviews(self.db, later, False), [first | {"expired": True}])
        copy = self.db.with_name("checked.sqlite")
        backup(self.db, copy)
        self.assertEqual(public_reviews(copy, now, False), [first | {"expired": True}])

    def test_refuse_incomplete_or_misattributed_next_session(self):
        for field in ("gap", "skip_open", "holiday", "future", "unlicensed", "wrong_name",
                      "wrong_date", "other", "batch", "boolean"):
            data, ref, permit, now = with_next()
            packet = data["market"]["next_session"]["payload"]
            stocks = packet["securities"]
            item, = stocks.values()
            if field == "gap":
                del packet["calendar"][1]
            if field == "skip_open":
                packet["calendar"][-1]["is_open"] = False
                packet["calendar"].append(dict(trade_date="2026-10-09", is_open=True))
                item["trade_date"] = "2026-10-09"
            if field == "holiday":
                packet["calendar"].pop()
                packet["calendar"][-1]["is_open"] = True
                item["trade_date"] = "2026-10-07"
            if field == "future":
                packet["known_at"] = (now + timedelta(seconds=1)).isoformat()
            if field == "unlicensed":
                permit["sources"].remove("unit-roster")
            if field == "wrong_name":
                item["name"] = "同代码另一名称"
            if field == "wrong_date":
                item["trade_date"] = "2026-10-09"
            if field == "other":
                stocks["SZ:stock:990098"] = item
            if field == "batch":
                packet["batch_id"] = "other"
            if field == "boolean":
                item["tradable"] = 1
            with self.subTest(field=field), self.assertRaises(ValueError):
                analyze(data, ref, now, permit)

    def test_plan_uses_unresolved_chains_as_of_decision_not_later_release(self):
        from tests.test_events import event_fixture, revision
        from tianshu.events import ingest_events

        data, ref, permit, now = with_next()
        d, r, p = fixture("daily", day="2026-09-29")
        previous = datetime.fromisoformat(r["as_of"])
        prior = analyze(d, r, previous, p)
        save(self.db, prior, previous)
        batch, rights = event_fixture(prior)
        rights["valid_until"] = (now + timedelta(hours=1)).isoformat()
        ingest_events(self.db, batch, rights, previous + timedelta(minutes=1))
        later = now + timedelta(seconds=3)
        release = revision(batch["events"][0], "ok", "resolve", "resolved", "新依据解除")
        ingest_events(self.db, batch | {"events": [release]}, rights, later)
        run = analyze(data, ref, now, permit)
        save(self.db, run, later)
        review = public_reviews(self.db, later, False)[0]
        row, = review["rows"]
        self.assertEqual((row["status"], row["candidate"], review["coverage"]["candidates"]),
                         ("eligible", False, 0))
        self.assertIn("关联事件", row["plan"])
        self.assertNotIn("event_hold", row)
        self.assertEqual(public_reviews(self.db, now, False)[0]["rows"][0]["event_hold"], "block")

    def test_later_import_cannot_rewrite_the_plan_even_if_published_yesterday(self):
        from tests.test_events import event_fixture
        from tianshu.events import ingest_events

        data, ref, permit, now = with_next()
        d, r, p = fixture("daily", day="2026-09-29")
        previous = datetime.fromisoformat(r["as_of"])
        prior = analyze(d, r, previous, p)
        save(self.db, prior, previous)
        batch, rights = event_fixture(prior)
        rights["valid_until"] = (now + timedelta(hours=1)).isoformat()
        later = now + timedelta(microseconds=1)
        ingest_events(self.db, batch, rights, later)
        save(self.db, analyze(data, ref, now, permit), later)
        review = public_reviews(self.db, later, False)[0]
        row, = review["rows"]
        self.assertEqual((row["candidate"], review["coverage"]["candidates"], row["event_hold"]),
                         (True, 1, "block"))

    def test_never_upgrade_hard_risk_or_missing_qualification(self):
        for reason in ("is_st", "tradable", "missing", "blocked"):
            data, ref, permit, now = with_next()
            scope = data["market"]["next_session"]["payload"]["securities"]
            item, = scope.values()
            if reason == "missing":
                scope.clear()
            elif reason == "blocked":
                data["market"]["risk"].update(blocked=True, reason="合成硬风险")
            else:
                item[reason] = reason == "is_st"
            run = analyze(data, ref, now, permit)
            review = _snapshot(run, now.isoformat(), None)
            row, = review["rows"]
            self.assertFalse(row["candidate"])
            self.assertEqual(row["reasons"], run["rows"][0]["reasons"])
            self.assertEqual(review["coverage"]["blocked"], int(reason == "blocked"))

    def test_explicit_market_denominators_and_unknowns(self):
        data, ref, permit = breadth_fixture()
        run = analyze(data, ref, AS_OF, permit)
        save(self.db, run, AS_OF)
        record, = public_reviews(self.db, AS_OF, False)
        self.assertEqual(record["breadth"]["qualified_observed"], 4)
        self.assertEqual(record["breadth"]["universe_size"], 5)
        self.assertEqual(record["market"]["count"], 1)
        self.assertEqual(record["coverage"]["matched_missing"], 1)
        self.assertEqual(record["coverage"]["relay_missing"], 1)
        self.assertEqual(record["coverage"]["candidates"], 0)
        self.assertIsNone(record["next_date"])
        self.assertIsNone(record["session_failures"])
        data, ref, permit = market_fixture()
        record = _snapshot(analyze(data, ref, AS_OF, permit), AS_OF.isoformat(), None)
        self.assertEqual(record["market"]["sectors"][0]["size"], 5)
        self.assertEqual(record["indexes"][0]["name"], "合成指数")

    def test_matches_are_separate_from_indications_and_touches(self):
        data, ref, permit = fixture()
        run = analyze(data, ref, AS_OF, permit)
        row, = run["rows"]
        def point(price, clock):
            timestamp = "2020-01-02T" + clock + "+08:00"
            return dict(price=price, source="unit-local", source_time=timestamp, received_time=timestamp)
        auction = dict(indicative=point("99", "09:21:00"))
        reading = {k: row[k] for k in ("entity_id", "name", "sector", "prior")}
        reading.update(point("102", "15:00:00"), kind="close", status="观察", auction=auction,
                       relay=dict(touched=True, confirmed_close=False))
        session = {k: run[k] for k in ("mode", "trade_date", "batch_id", "as_of")}
        session.update(rows=[reading], coverage=dict(failed=1))
        absent = _snapshot(run, AS_OF.isoformat(), session)
        self.assertEqual((absent["coverage"]["matched"], absent["coverage"]["indicative"],
                          absent["session_failures"], absent["ladder"]), (0, 1, 1, []))
        reading["relay"] = dict(touched=True, confirmed_close=True, sealed=True, streak=2)
        auction["matched"] = point("100", "09:25:00")
        complete = _snapshot(run, AS_OF.isoformat(), session)
        self.assertEqual(complete["rows"][0]["matched"], "100")
        self.assertEqual(complete["ladder"], [dict(streak=2, members=[row["entity_id"]])])
        for patch in (dict(mode="synthetic"), dict(batch_id="other"),
                      dict(as_of=(AS_OF + timedelta(seconds=1)).isoformat())):
            with self.assertRaises(ValueError):
                _snapshot(run, AS_OF.isoformat(), session | patch)
        reading["price"] = "101"
        self.assertFalse(_snapshot(run, AS_OF.isoformat(), session)["ladder"])

    def test_damage_cannot_recreate_a_plan_or_be_backed_up(self):
        data, ref, permit, now = with_next()
        run = analyze(data, ref, now, permit)
        altered = deepcopy(run)
        altered["next_session"]["trade_date"] = "2026-10-09"
        with self.assertRaises(ValueError):
            save(self.db, altered, now)
        self.assertEqual(public_reviews(self.db, now, False), [])
        save(self.db, run, now)
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("DELETE FROM close_reviews")
            with self.assertRaises(ValueError):
                check_reviews(con)
        with self.assertRaises(ValueError):
            public_reviews(self.db, now, False)
        target = self.db.with_name("invalid.sqlite")
        with self.assertRaises(ValueError):
            backup(self.db, target)
        self.assertFalse(target.exists())


if __name__ == "__main__":
    unittest.main()
