"""Isolated, fictional close reviews. No data provider or notification channel."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal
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


def with_next(mode="daily", *, sealed=False):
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
    if sealed:
        quote, = data["observations"]
        quote["payload"]["close_cny_unadjusted"] = ref["closes"][stock["entity_id"]] = 110
        stock["bar"] = dict(quote, payload=dict(entity_id=stock["entity_id"], trade_date=scope,
            batch_id=ref["batch_id"], known_at=ref["as_of"], upstream="unit-primary", evidence_ref="unit-limit",
            currency="CNY", volume_unit="share", price_basis="unadjusted",
            open=100, low=99, high=110, close=110, volume=50_000, upper_limit=110, lower_limit=90, limit_pct=10))
    return data, ref, permit, now


class ReviewTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "review.sqlite"

    def test_missing_research_and_risk_survive_archive_and_public_views(self):
        from tianshu.web import public_runs
        data, ref, permit = fixture()
        data["evidence"][0].pop("sector_risk")
        run = analyze(data, ref, AS_OF, permit)
        save(self.db, run, AS_OF)
        review, = public_reviews(self.db, AS_OF, False)
        row, = review["rows"]
        pending = next(p for p in row["research_pending"] if p["name"] == "趋势轨道")
        self.assertTrue(pending["reasons"])
        self.assertNotIn("趋势轨道", row["research"])
        self.assertFalse(row["candidate"])
        self.assertEqual(review["coverage"]["risks_missing"], 1)
        public, = public_runs(self.db, AS_OF, False)
        self.assertEqual(row["risk"], public["rows"][0]["risk"])
        self.assertNotEqual(next(s for k, s, _ in row["risk"] if k == "板块"), "clear")
        self.assertEqual(public_reviews(self.db, AS_OF, False), [review])

    def test_research_veto_metadata_survives_freeze_without_becoming_a_hit(self):
        from tianshu.pool_archive import public_pools
        from tianshu.web import public_runs
        data, ref, permit = fixture()
        data["market"]["risk"].update(blocked=True, reason="合成硬风险")
        run = analyze(data, ref, AS_OF, permit)
        save(self.db, run, AS_OF)
        report, = public_reviews(self.db, AS_OF, False)
        row, = report["rows"]
        original, = run["rows"]
        pools = public_pools(self.db, AS_OF, False, original["signal_id"], original["snapshot_id"])
        detail, = pools["rows"]
        vetoes = [p for p in detail["patterns"] if p.get("risk_blocked")]
        self.assertTrue(vetoes)
        for fact in vetoes:
            frozen = next(p for p in row["research_pending"]
                          if (p["group"], p["name"]) == (fact["group"], fact["name"]))
            self.assertTrue(frozen["risk_blocked"])
            self.assertIs(frozen["observed_hit"], fact["observed_hit"])
            self.assertEqual(frozen["reasons"], fact["reasons"])
            self.assertNotIn("战法 · " + fact["name"], row["research"])
        public, = public_runs(self.db, AS_OF, False)
        self.assertEqual(public["rows"][0]["status"], "blocked")
        self.assertFalse(row["candidate"])
        self.assertTrue(row["research_pending"])

    def test_next_open_uses_its_own_official_reference_and_never_changes_the_plan(self):
        from tests.test_pool_input import record
        from tianshu.journal import _utc
        from tianshu.archive import list_runs
        for change in ("unchanged", "renamed", "uncovered"):
            db = self.db.with_name(change + ".sqlite")
            day, later = "2026-07-07", "2026-07-08"
            data, ref, permit = record(day, next_day=later)
            data["mode"] = permit["mode"] = "daily"
            stock, = data["evidence"]
            if change != "uncovered":
                data["market"]["next_session"]["payload"]["securities"][stock["entity_id"]] = dict(
                    name=stock["name"], is_st=False, tradable=True, trade_date=later)
            now = datetime.fromisoformat(ref["as_of"])
            save(db, analyze(data, ref, now, permit), now)
            prior, = public_reviews(db, now, False)
            self.assertNotIn("later_openings", prior)
            data, ref, permit = record(later)
            data["mode"] = permit["mode"] = "daily"
            newer, = data["evidence"]
            newer["bar"]["payload"]["open"] = Decimal("9.90")
            if change == "renamed":
                newer["name"] = permit["master"]["securities"][newer["entity_id"]]["name"] = "另一证券"
            captured = datetime.fromisoformat(ref["as_of"]) + timedelta(seconds=1)
            save(db, analyze(data, ref, captured, permit), captured)
            self.assertNotIn("later_openings", public_reviews(db, captured-timedelta(seconds=1), False)[-1])
            old = public_reviews(db, captured, False)[-1]
            self.assertEqual(old["rows"], prior["rows"])
            if change == "unchanged":
                point = old["later_openings"][prior["rows"][0]["signal_id"]]
                self.assertEqual((point["date"], point["low_open"], point["gap_pct"], point["known_at"]),
                                 (later, True, "-1.00", _utc(captured)))
            else:
                self.assertNotIn("later_openings", old)
            self.assertNotIn("later_openings", list_runs(db, captured)[-1])

    def test_adverse_move_needs_the_full_interval_after_verification_not_the_daily_low(self):
        data, ref, permit = market_fixture()
        stock, = data["evidence"]
        start = "2020-01-02T14:55:00+08:00"
        bars = stock["minutes"]["payload"]["bars"]
        for k in range(5):
            end = (datetime.fromisoformat(start) + timedelta(minutes=k+1)).isoformat()
            bars.append(dict(end=end, open=102, high=102, low=101, close=102, volume=10, amount=1018))
        run = analyze(data, ref, AS_OF, permit)
        row, = run["rows"]
        session = {k: run[k] for k in ("mode", "trade_date", "batch_id", "as_of")}
        first = dict(phase="下午连续竞价", first_at=start, first_checked_at=start, first_price="102",
                     first_source_time=start, first_received_time=start)
        reading = {k: row[k] for k in ("entity_id", "name", "sector", "prior")}
        board = dict(touched=True, confirmed_close=False, first_at="2020-01-02T09:32:00+08:00",
                     last_at="2020-01-02T09:32:00+08:00", sealed=False, breaks=1, seal_shares=0)
        reading.update(kind="close", status="观察", auction={}, price="102", relay=board,
                       received_time=ref["as_of"], screens=[first])
        session.update(rows=[reading], coverage=dict(failed=0))
        review = _snapshot(run, AS_OF.isoformat(), session)["rows"][0]
        self.assertEqual(review["limit_state"], "炸板")
        path = review["screens"][0]["after"]
        self.assertFalse(path["first_seal_after"])
        self.assertEqual((path["mae_pct"], path["minutes"], path["expected_minutes"]), ("-0.98", 5, 5))
        self.assertNotIn("after", first)
        first.update(first_checked_at="2020-01-02T14:55:01+08:00")
        partial = _snapshot(run, AS_OF.isoformat(), session)["rows"][0]["screens"][0]["after"]
        self.assertIsNone(partial["mae_pct"])
        self.assertTrue(partial["partial_first"])
        self.assertEqual((partial["minutes"], partial["observed_adverse_pct"]), (4, "-0.98"))
        first.update(first_checked_at=start)
        del bars[-2]
        run = analyze(data, ref, AS_OF, permit)
        sparse = _snapshot(run, AS_OF.isoformat(), session)["rows"][0]["screens"][0]["after"]
        self.assertIsNone(sparse["mae_pct"])
        self.assertEqual(sparse["minutes"], 4)
        reading.update(name="原日线另一名称")
        conflict = _snapshot(run, AS_OF.isoformat(), session)["rows"][0]
        self.assertEqual(conflict["session_status"], "冲突")
        self.assertNotIn("screens", conflict)
        self.assertNotIn("limit_state", conflict)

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

        data, ref, permit, now = with_next(sealed=True)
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
        self.assertEqual(row["comparison"], "关联事件风险拦截")
        self.assertEqual(review["coverage"]["comparisons"], {"关联事件风险拦截": 1})
        self.assertEqual(row["reasons"], run["rows"][0]["reasons"])
        held = _snapshot(run, now.isoformat(), None, {row["signal_id"]: "review"})
        self.assertEqual(held["coverage"]["comparisons"], {"关联事件待复核": 1})
        self.assertEqual(public_reviews(self.db, now, False)[0]["rows"][0]["event_hold"], "block")

    def test_later_import_cannot_rewrite_the_plan_even_if_published_yesterday(self):
        from tests.test_events import event_fixture
        from tianshu.events import ingest_events

        data, ref, permit, now = with_next(sealed=True)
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
        self.assertEqual(row["comparison"], "日线入选")
        self.assertEqual(review["coverage"]["comparisons"], {"日线入选": 1})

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
