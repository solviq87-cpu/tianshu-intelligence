"""Fictitious, isolated end-to-end evidence. No permissions or actual market data."""

from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tianshu.archive import backup, list_runs, save
from tianshu.pipeline import analyze
from tianshu.pool_archive import prior_bars, public_pools
from tianshu.session_store import ingest_session
from tests.test_market import market_fixture
from tests.test_session import A, DAY, BATCH, packet, session_fixture, ts


def pool_fixture():
    """A single original close with an independently bound, fictional board receipt."""
    data, ref, grant = json.loads(json.dumps(market_fixture()).replace("2020-01-02", DAY)
                                 .replace("SZ:stock:990099", A).replace("test-only", BATCH))
    stock, = data["evidence"]
    stock.update(name="合成甲", sector="合成板块")
    grant["master"]["securities"][A].update(name=stock["name"], sector=stock["sector"])
    del stock["minutes"], data["market"]["context"]
    bar = stock["bar"]["payload"]
    bar.update(open=99, high=102, upper_limit=102, lower_limit=98, limit_pct=2, volume=51000)

    def proof(**fields):
        return stock["bar"] | {"payload": {k: bar[k] for k in (
            "entity_id", "upstream", "trade_date", "batch_id", "known_at", "evidence_ref")} | fields}

    stock["relay_review"] = proof(archive="relay", level=2, target_level=3, sector=stock["sector"],
                                  market_height=3, reasons=["虚构归档收盘接力"], valid_from=ts("15:01:00"),
                                  valid_until=ts("16:00:00"), revoked_at=None)
    stock["pattern_inputs"] = proof(sector=stock["sector"], values=dict(auction_price=99, sector_pct=2,
        sector_limit_count=2, seal_amount_cny=102*7000, auction_amount_cny=100000, breaks=0, streak=2))
    stock["research"] = [proof(field="daily_return_pct", value=2, unit="percent", observed_at=ts("15:00:00"),
                               recorded_at=ref["as_of"]),
                         proof(field="volume_ratio", value=2, unit="ratio", observed_at=ts("15:00:00"),
                               recorded_at=ref["as_of"])]
    session, rights, _ = session_fixture("15:02:00")
    rights["master"]["securities"][A].update(limit_up_cny=102, limit_down_cny=98)
    rights.update(mode="historical", valid_until=grant["valid_until"], local_analysis_and_archive=True)
    session["mode"] = "historical"
    session["observations"] = [q for q in session["observations"]
                               if q["payload"]["kind"] not in ("trade", "indicative")]
    board = dict(first_at=ts("10:10:00"), last_at=ts("10:10:00"), breaks=0, sealed=True,
                 seal_shares=7000, previous_streak=1, sector_streak=3, amount_cny=stock["amount"])
    session["observations"].append(packet(A, "15:00:00", "close", 102, board=board))
    session, rights = json.loads(json.dumps([session, rights]).replace("synthetic-", "unit-"))
    return data, ref, grant, session, rights


class FrozenPools(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.db = Path(temp.name) / "archive.sqlite"
        self.now = datetime.now(timezone.utc)

    def test_linked_session_is_frozen_only_once_and_restored(self):
        data, ref, grant, session, rights = pool_fixture()
        ingest_session(self.db, session, rights, self.now)
        run = analyze(data, ref, self.now, grant)
        original = deepcopy(run)
        save(self.db, run, self.now)
        self.assertEqual(run, original)
        row = run["rows"][0]
        query = self.now, False, row["signal_id"], row["snapshot_id"]
        frozen = public_pools(self.db, *query)
        views = {p["name"]: p for p in frozen["pools"]}
        self.assertEqual(views["二进三"]["members"], views["连板接力"]["members"])
        self.assertEqual(views["二进三"]["members"][0]["signal_id"], row["signal_id"])
        self.assertEqual(views["涨停图谱"]["state"], "ready")
        self.assertEqual(views["全市场扫描"]["state"], "not_run")
        self.assertTrue(next(t["hit"] for t in frozen["rows"][0]["patterns"] if t["name"] == "量价齐升"))
        self.assertIsNone(public_pools(self.db, self.now, True, *query[2:]))
        self.assertIsNone(public_pools(self.db, *query[:-1], "other"))
        self.assertNotIn("private-", json.dumps(frozen))
        # A later import must not alter the first determination.
        session["as_of"] = ts("15:06:00")
        ingest_session(self.db, session, rights, self.now)
        save(self.db, run, self.now)
        copy = self.db.with_suffix(".backup")
        backup(self.db, copy)
        self.assertEqual(public_pools(copy, *query), frozen)
        with closing(sqlite3.connect(copy)) as con, con:
            con.execute("UPDATE pool_bars SET bar='{}'")
        with self.assertRaises(ValueError):
            backup(copy, self.db.with_suffix(".corrupt"))

    def test_confirmed_board_supplies_both_rules_without_a_second_seal_score(self):
        for shares, first, research in ((15_000, True, True), (14_999, False, True),
                                        (2_500, False, True), (2_499, False, False), (None, None, None)):
            with self.subTest(shares=shares):
                db = self.db.with_suffix(f".{shares}")
                data, ref, grant, session, rights = pool_fixture()
                stock, = data["evidence"]
                del stock["relay_review"], stock["pattern_inputs"]
                close = session["observations"][-1]["payload"]
                if shares is None:
                    # A price at the upper limit alone proves no queue or first board.
                    del close["board"]
                else:
                    close["board"].update(previous_streak=0, seal_shares=shares)
                ingest_session(db, session, rights, self.now)
                if shares == 15_000:
                    false_ratio = deepcopy(stock["research"][0])
                    false_ratio["payload"].update(field="seal_turnover_ratio", unit="ratio", value=1)
                    stock["research"].append(false_ratio)
                    with self.assertRaisesRegex(ValueError, "冲突"):
                        save(db, analyze(data, ref, self.now, grant), self.now)
                    self.assertFalse(list_runs(db, self.now))
                    stock["research"].pop()
                run = analyze(data, ref, self.now, grant)
                save(db, run, self.now)
                row, = run["rows"]
                view = public_pools(db, self.now, False, row["signal_id"], row["snapshot_id"])
                rules = {p["name"]: p for p in view["rows"][0]["patterns"]}
                self.assertIs(rules["首板封单"]["hit"], first)
                self.assertIs(rules["首板"]["hit"], research)
                if shares:
                    self.assertIn("竞价成交", rules["首板封单"]["reasons"][0])
                    self.assertIn("竞价成交", rules["首板"]["reasons"][-1])
                self.assertFalse(any(p["formal"] for group in view["pools"] for p in group["members"]))

    def test_wrong_identity_and_cross_source_disagreement_are_atomic(self):
        data, ref, grant, session, rights = pool_fixture()
        ingest_session(self.db, session, rights, self.now)
        for key, change in (("research", {"unit": "CNY"}), ("relay_review", {"level": 3, "target_level": 4}),
                            ("pattern_inputs", {"sector": "错板块"}), ("bar", {"limit_pct": 10}),
                            ("research", {"upstream": "other"}), ("research", {"entity_id": "other"})):
            item = deepcopy(data)
            packet = item["evidence"][0][key]
            if isinstance(packet, list):
                packet = packet[0]
            packet["payload"].update(change)
            with self.subTest(key=key, change=change), self.assertRaises(ValueError):
                save(self.db, analyze(item, ref, self.now, grant), self.now)
        self.assertFalse(list_runs(self.db, self.now))

    def test_history_breaks_on_missing_trade_day_and_reference_change(self):
        for day, prior, expected in (("2026-07-03", 100, 1), ("2026-07-06", 102, 2),
                                     ("2026-07-07", 100, 1), ("2026-07-09", 102, 1)):
            data, ref, scope = json.loads(json.dumps(market_fixture()).replace("2020-01-02", day))
            q = data["observations"][0]
            q["payload"]["reference_close_cny"] = ref["reference_closes"][q["entity_id"]] = prior
            run = analyze(data, ref, self.now, scope)
            save(self.db, run, self.now)
            r = run["rows"][0]
            found = public_pools(self.db, self.now, False, r["signal_id"], r["snapshot_id"])
            self.assertEqual(found["rows"][0]["history_count"], expected)

    def test_same_code_and_price_do_not_join_windows_across_a_name_change(self):
        from tests.test_pool_input import record

        days = ["2026-07-01", "2026-07-02", "2026-07-03", "2026-07-06", "2026-07-07"]
        for day, name, count in zip(days, ("合成甲", "合成乙", "合成乙", "合成甲", "合成甲"), (1, 1, 2, 1, 2)):
            data, ref, grant = record(day)
            stock, = data["evidence"]
            stock["name"] = grant["master"]["securities"][stock["entity_id"]]["name"] = name
            run = analyze(data, ref, self.now, grant)
            save(self.db, run, self.now)
            row, = run["rows"]
            frozen = public_pools(self.db, self.now, False, row["signal_id"], row["snapshot_id"])
            self.assertEqual(frozen["rows"][0]["history_count"], count)
        restored = self.db.with_suffix(".copy")
        backup(self.db, restored)
        with closing(sqlite3.connect(restored)) as con:
            # Old archives have only the snapshot key on the bar. Resolve
            # each name from the original frozen decision, without backfill.
            self.assertTrue(all("name" not in json.loads(raw) for raw, in con.execute("SELECT bar FROM pool_bars")))
            previous = prior_bars(con, run, row)
            self.assertEqual([b["trade_date"] for b in previous], [days[-2]])
        save(restored, run, self.now)
        self.assertEqual(public_pools(restored, self.now, False, row["signal_id"], row["snapshot_id"]), frozen)
