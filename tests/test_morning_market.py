"""Fictitious original pairs only. No subscription, data provider or real authorization."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.test_auto_session import live_profile
from tests.test_collection import feeds
from tests.test_review import with_next
from tests.test_session import A, DAY, live_batch, packet
from tianshu.archive import save
from tianshu.pipeline import analyze
from tianshu.scheduler import run
from tianshu.session import analyze_session
from tianshu.session_store import ingest_session, session_reader


def local(clock):
    return "2026-10-08T" + clock + "+08:00"


def session(clock="09:05:00", *ticks, batch="morning"):
    data, permit, _ = live_batch(batch, clock, *ticks)
    data, permit = json.loads(json.dumps([data, permit], ensure_ascii=False).replace(
        DAY, "2026-10-08").replace(A, "SZ:stock:009999").replace("合成甲", "合成测试股").replace("合成板块", "测试板块"))
    permit["master"]["securities"]["SZ:stock:009999"]["reference_close_cny"] = 102
    for p in data["observations"]:
        p["payload"]["reference_close_cny"] = 102
    return data, permit


def pairs():
    data, permit = session()
    instruments, packets = {}, []
    permit["overseas"] = dict(trade_date=data["trade_date"], batch_id=data["batch_id"], source="unit-book",
        upstream="unit-book", evidence_ref="private-right", calendar_ref="private-calendar",
        calendar_source="unit-origin", calendar_known_at=local("08:00:00"),
        valid_from=local("08:00:00"), valid_until=local("10:00:00"), instruments=instruments)
    for key, zone, phase, unit, ref, current in (
        ("US:index:SPX", "America/New_York", "close", "point", "2026-10-06T16:00:00-04:00", "2026-10-07T16:00:00-04:00"),
        ("HK:index:HSI", "Asia/Hong_Kong", "close", "point", "2026-10-06T16:10:00+08:00", "2026-10-07T16:10:00+08:00"),
        ("SGX:future:A50", "Asia/Singapore", "trade", "point", local("09:00:00"), local("09:04:00")),
        ("FX:spot:USDCNH", "UTC", "spot", "CNH/USD", "2026-10-08T00:00:00Z", "2026-10-08T01:04:00Z"),
        ("COMEX:future:GC", "America/Chicago", "trade", "USD/troy_oz", "2026-10-07T17:01:00-05:00",
         "2026-10-07T20:03:00-05:00"),
    ):
        market_day = current[:10] if phase == "close" else data["trade_date"]
        spec = dict(contract=None, is_open=True, ordinary_session=True, market_date=market_day,
                    reference_time=ref, reference_open=True)
        if ":future:" in key:
            spec.update(contract="2026-12", last_trade_date="2026-12-29")
        instruments[key] = spec
        for role, stamp, value in (("reference", ref, 100), ("value", current, 101)):
            payload = dict(entity_id=key, trade_date=data["trade_date"], batch_id=data["batch_id"],
                           market=key.split(":")[0], market_date=stamp[:10] if phase == "close" else market_day,
                           timezone=zone, phase=phase, unit=unit, contract=spec["contract"], value=value, role=role,
                           upstream="unit-book", evidence_ref="private-print", known_at=local("09:04:59"))
            packets.append(dict(schema_version=0, entity_id=key, source="unit-book", quality="available",
                                source_time=stamp, received_time=local("09:04:58"), payload=payload))
    data["overseas"] = packets
    return data, permit


class MorningMarketTests(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "daily.sqlite"
        data, ref, permit, close = with_next()
        data, ref, permit = json.loads(json.dumps([data, ref, permit]).replace("990099", "009999"))
        permit["valid_until"] = local("17:00:00")
        save(self.db, analyze(data, ref, close, permit), close)
        self.now = datetime.fromisoformat(local("09:05:00"))
        self.read = session_reader(self.db, False, lambda: self.now)

    def test_only_same_batch_and_live_grant_can_see_the_frozen_pairs(self):
        data, rights = pairs()
        self.assertEqual(analyze_session(data, rights, self.now), analyze_session(*session(), self.now))
        self.assertTrue(ingest_session(self.db, data, rights, self.now, guarded=True))
        self.assertFalse(ingest_session(self.db, data, rights, self.now, guarded=True))
        self.assertNotIn("morning", self.read())
        self.now = datetime.fromisoformat(local("09:10:00"))
        before = self.read()["morning"]
        facts = before["overseas"]
        self.assertEqual(len(facts["rows"]), 5)
        self.assertFalse(facts["missing"])
        self.assertEqual({r["change_pct"] for r in facts["rows"]}, {"+1.00"})
        self.assertNotIn("private-", json.dumps(before))
        ticks = [packet(A, "09:25:00", "matched", 99)]
        for t in ("09:25:02", "09:30:02"):
            if t.startswith("09:30"):
                ticks.append(packet(A, "09:30:01", "trade", 103))
            self.now = datetime.fromisoformat(local(t))
            ingest_session(self.db, *session(t, *ticks), self.now)
            view = session_reader(self.db, False, lambda: self.now)()
            self.assertEqual(view["morning"]["overseas"], facts)
            self.assertEqual(view["morning"]["watch"], before["watch"])
            self.assertTrue(view["morning"]["watch"][0]["aligned"])
            self.assertFalse(view["formal"])
        self.now = datetime.fromisoformat(local("09:59:59"))
        self.assertEqual(self.read()["refresh_after_ms"], 1000)
        self.now += timedelta(seconds=1)
        self.assertNotIn("overseas", self.read()["morning"])
        self.assertEqual(self.read()["morning"]["watch"], before["watch"])

    def test_no_late_insert_or_replacement_or_cross_batch_borrowing(self):
        data, permit = pairs()
        with self.assertRaisesRegex(ValueError, "首批"):
            ingest_session(self.db, data, permit, self.now + timedelta(minutes=6))
        ingest_session(self.db, data, permit, self.now)
        data["overseas"][1]["payload"]["value"] += 1
        with self.assertRaisesRegex(ValueError, "不同原件"):
            ingest_session(self.db, data, permit, self.now)
        self.now += timedelta(minutes=1)
        data["as_of"] = self.now.isoformat()
        with self.assertRaisesRegex(ValueError, "首批"):
            ingest_session(self.db, data, permit, self.now)
        self.now += timedelta(minutes=4)
        self.assertEqual(self.read()["morning"]["overseas"]["rows"][0]["value"]["value"], "101")
        self.now += timedelta(minutes=1)
        ingest_session(self.db, *session("09:11:00", batch="other"), self.now)
        self.assertNotIn("overseas", self.read()["morning"])

    def test_reject_unlicensed_future_misbound_and_non_comparable_originals(self):
        cases = (
            ("no grant", lambda d, g, p: g.pop("overseas")),
            ("missing leg", lambda d, g, p: p.pop()),
            ("duplicate", lambda d, g, p: p.__setitem__(3, p[2])),
            ("revision", lambda d, g, p: p[3]["payload"].update(revision=1)),
            ("wrong batch", lambda d, g, p: p[3]["payload"].update(batch_id="other")),
            ("source", lambda d, g, p: p[1].update(source="unit-origin")),
            ("unapproved", lambda d, g, p: g["sources"].remove("unit-origin")),
            ("same calendar", lambda d, g, p: g["overseas"].update(calendar_source="unit-book")),
            ("calendar future", lambda d, g, p: g["overseas"].update(calendar_known_at=local("09:06:00"))),
            ("expired", lambda d, g, p: g["overseas"].update(valid_until=local("09:10:00"))),
            ("closed", lambda d, g, p: g["overseas"]["instruments"]["HK:index:HSI"].update(is_open=False)),
            ("wrong offset", lambda d, g, p: p[1].update(source_time="2026-10-07T16:00:00-05:00")),
            ("stale", lambda d, g, p: p[1].update(quality="stale")),
            ("weekend", lambda d, g, p: p[0].update(source_time="2026-10-04T16:00:00-04:00")),
            ("wrong date", lambda d, g, p: p[1]["payload"].update(market_date="2026-10-08")),
            ("HK indication", lambda d, g, p: p[3]["payload"].update(phase="indicative")),
            ("HK opening", lambda d, g, p: p[3].update(source_time=local("09:01:00"))),
            ("A50 board", lambda d, g, p: p[5]["payload"].update(market="SZ")),
            ("roll", lambda d, g, p: p[4]["payload"].update(contract="2026-11")),
            ("wrong currency", lambda d, g, p: p[6]["payload"].update(unit="CNY/USD")),
            ("wrong benchmark time", lambda d, g, p: p[6].update(source_time="2026-10-08T00:01:00Z")),
            ("future", lambda d, g, p: p[5].update(source_time=local("09:11:00"))),
            ("future receipt", lambda d, g, p: p[5].update(received_time=local("09:06:00"))),
            ("first known", lambda d, g, p: p[5]["payload"].update(known_at=local("09:04:01"))),
            ("zero", lambda d, g, p: p[6]["payload"].update(value=0)),
            ("overnight trade date", lambda d, g, p: p[9]["payload"].update(market_date="2026-10-07")),
        )
        for label, change in cases:
            data, permit = pairs()
            change(data, permit, data["overseas"])
            with self.subTest(case=label), self.assertRaises(ValueError):
                ingest_session(self.db, data, permit, self.now)
        self.now += timedelta(minutes=5)
        self.assertNotIn("overseas", self.read()["morning"])

    def test_existing_context_request_stamps_receipt_and_keeps_facts_after_phase_change(self):
        data, rights = pairs()
        calls, replies = [], {}
        url = self.enterContext(feeds(replies, calls))
        plan = live_profile(url, data, rights)
        plan["sources"] += ["unit-fill", "unit-other"]
        plan["valid_from"], plan["valid_until"] = local("08:00:00"), local("18:00:00")
        plan["intraday"]["overseas"] = rights["overseas"]
        wire = deepcopy(data["overseas"][:2])
        for p in wire:
            del p["received_time"], p["payload"]["known_at"]
        replies["context"] = dict(calendar=rights["calendar"], master=rights["master"], overseas=wire)
        def cycle():
            return run(self.db, plan, clock=lambda: self.now, once=True)["session"]
        self.assertEqual(cycle()["state"], "prepared")
        self.assertEqual([route for route, _ in calls], ["context"])
        self.assertNotIn("overseas", calls[0][1])
        self.now += timedelta(minutes=5)
        facts = self.read()["morning"]["overseas"]
        self.assertEqual(len(facts["missing"]), 4)
        current = facts["rows"][0]["value"]
        self.assertEqual(current["known_at"], current["received_time"])
        self.assertEqual(datetime.fromisoformat(current["known_at"]), self.now - timedelta(minutes=5))
        self.now = datetime.fromisoformat(local("09:25:02"))
        replies["context"] = dict(calendar=dict(rights["calendar"], phase="开盘撮合"), master=rights["master"])
        replies["primary"] = replies["fallback"] = []
        self.assertNotEqual(cycle()["state"], "rejected")
        after = self.read()
        self.assertEqual(after["phase"], "开盘撮合")
        self.assertEqual(after["morning"]["overseas"], facts)

    def test_new_year_rollover_uses_exchange_time_and_rejects_closed_day(self):
        data, rights = pairs()
        data["overseas"] = data["overseas"][:2]
        grant = rights["overseas"]
        grant["instruments"] = {"US:index:SPX": grant["instruments"]["US:index:SPX"]}
        data, rights = json.loads(json.dumps([data, rights]).replace("2026-10-08", "2027-01-04").replace(
            "2026-10-07", "2026-12-31").replace("2026-10-06", "2026-12-30").replace("-04:00", "-05:00"))
        now = datetime.fromisoformat(data["as_of"])
        self.assertTrue(ingest_session(self.db, data, rights, now))
        data["overseas"][1]["source_time"] = "2027-01-01T16:00:00-05:00"
        data["overseas"][1]["payload"]["market_date"] = "2027-01-01"
        rights["overseas"]["instruments"]["US:index:SPX"]["market_date"] = "2027-01-01"
        with self.assertRaises(ValueError):
            analyze_session(data, rights, now)

    def test_narrower_permission_hides_earlier_pairs_without_changing_original_plan(self):
        ingest_session(self.db, *pairs(), self.now)
        self.now = datetime.fromisoformat(local("09:10:00"))
        plan = self.read()["morning"]
        self.assertIn("overseas", plan)
        data, rights = session("09:25:02")
        rights["sources"].remove("unit-origin")
        self.now = datetime.fromisoformat(data["as_of"])
        ingest_session(self.db, data, rights, self.now)
        restricted = self.read()["morning"]
        self.assertNotIn("overseas", restricted)
        self.assertEqual(restricted["watch"], plan["watch"])

    def test_context_cannot_enable_itself_or_supply_local_clocks(self):
        data, rights = pairs()
        for case in ("no-grant", "receipt", "known"):
            with self.subTest(case=case), TemporaryDirectory() as folder:
                calls, replies = [], {}
                with feeds(replies, calls) as url:
                    plan = live_profile(url, data, rights)
                    plan["sources"] += ["unit-fill", "unit-other"]
                    plan["valid_from"], plan["valid_until"] = local("08:00:00"), local("18:00:00")
                    if case != "no-grant":
                        plan["intraday"]["overseas"] = rights["overseas"]
                    wire = deepcopy(data["overseas"][:2])
                    for p in wire:
                        if case != "receipt":
                            del p["received_time"]
                        if case != "known":
                            del p["payload"]["known_at"]
                    replies["context"] = dict(calendar=rights["calendar"], master=rights["master"], overseas=wire)
                    db = Path(folder) / "new.sqlite"
                    result = run(db, plan, clock=lambda: self.now, once=True)["session"]
                    self.assertEqual(result["state"], "rejected")
                    self.assertEqual([route for route, _ in calls], ["context"])
                    self.assertIsNone(session_reader(db, False, lambda: self.now)())
