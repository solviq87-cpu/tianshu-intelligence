"""Synthetic raw receipts and disposable loopback HTTP only. No provider or real observations."""
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest import TestCase

from contracts.observation import parse_timestamp
from tests.test_auto_session import live_profile, wire
from tests.test_collection import endpoint, feeds
from tests.test_refresh import Clock, controls, seed
from tests.test_session import A, B, BATCH, C, DAY, session_fixture, ts
from tests.test_session_selection import history
from tests.test_session_signals import pending, simultaneous
from tianshu.facts import _canonical
from tianshu.quote_rows import packets
from tianshu.refresh import refresh_source
from tianshu.scheduler import run
from tianshu.session import analyze_session, phase_end
from tianshu.session_store import ingest_session, public_session


def row(entity=A, at="09:59:58", **overrides):
    return dict(f12=entity[-6:], f13=int(entity.startswith("SH")), f124=int(parse_timestamp(ts(at)).timestamp()),
                f18=100, f2=101, f3=1, f5=100, f6=1010000, f15=104, f16=99, f17=100) | overrides


def clist(*rows):
    return json.dumps(dict(rc=0, data=dict(total=len(rows), diff=rows))).encode()


def text_row(entity=B, *, sina=False, patch=None):
    code = entity[-6:]
    if sina:
        start, sep, fields = "var hq_str_", ",", [""] * 33
        fields[0:6] = ["合成乙", "101", "100", "102", "103", "99"]
        fields[8:10] = ["10000", "1010000"]
        fields[30:] = [DAY, "09:59:58", "00"]
    else:
        start, sep, fields = "v_", "~", [""] * 46
        fields[1:7] = ["合成乙", code, "102", "100", "101", "100"]
        fields[30:35] = ["20260707095958", "2", "2", "103", "99"]
        fields[37] = "101"
    for pos, change in (patch or {}).items():
        fields[pos] = change
    return (start + entity[:2].lower() + code + '="' + sep.join(fields) + '";').encode("gb18030")


def project(raw, kind="eastmoney-clist", *, entities=(A, B, C), received=ts("10:00:00"), ttl=600):
    return packets(kind, raw, entities, DAY, BATCH, "synthetic-quote", "synthetic-origin", received, ttl)


class QuoteRowsTests(TestCase):
    def test_row_clock_not_batch_clock_and_independent_session_freshness(self):
        raw = clist(row(at="09:59:45"), row(B, "09:59:44"), row(C, "09:59:59"))
        snapshot, permit, now = session_fixture()
        prices = project(raw, received=now)
        for packet in prices:
            self.assertEqual(packet["payload"]["evidence_ref"], sha256(raw).hexdigest())
            self.assertEqual(parse_timestamp(packet["received_time"]), now)
        report = analyze_session(snapshot | dict(observations=prices), permit, now)
        self.assertEqual(report["coverage"]["delays_ms"], [1000, 15000, 16000])
        self.assertEqual(report["coverage"]["fresh"], 2)
        self.assertFalse(report["formal"])

    def test_nontrading_master_and_same_time_conflicts_survive_raw_projection(self):
        snapshot, permit, now = session_fixture()
        permit["master"]["securities"][C]["trade_status"] = "suspended"
        prices = project(clist(row(), row(f2=102, f3=2), row(B), row(B), row(C)))
        view = analyze_session(snapshot | dict(observations=prices), permit, now)
        self.assertEqual([(r["status"], r["price"]) for r in view["rows"]],
                         [("冲突", None), ("观察", "101"), ("暂停", None)])
        self.assertEqual(view["coverage"]["available"], 1)

    def test_wrong_identity_or_different_cumulative_amount_isolated_by_security(self):
        snapshot, permit, now = session_fixture()
        for name in ("*ST合成甲", "另一家企业"):
            quotes = project(clist(row(f14=name), row(B, f14="合成乙"), row(C), row(C, f6=1_010_001)))
            result = analyze_session(snapshot | dict(observations=quotes), permit, now)
            self.assertEqual([(r["status"], r["price"]) for r in result["rows"]],
                             [("冲突", None), ("观察", "101"), ("冲突", None)])

    def test_wrong_market_missing_clock_zero_trade_and_price_contradictions_are_local(self):
        bad = [row(**v) for v in (dict(f13=0), dict(f13=True), dict(f124=None), dict(f124=9999999999999),
               dict(f2="-"), dict(f18=False), dict(f3=None), dict(f3=0.99), dict(f4=-1), dict(f5=0),
               dict(f6=0), dict(f6=101), dict(f6="0.01", f15=None, f16=None),
               dict(f15=100), dict(f16=102), dict(f17=122),
               dict(trade_status="halted"), dict(f14="停牌"), dict(f17=float("nan")), dict(f124=1783000000))]
        bad += [row("SH:stock:000001"), row("BJ:stock:920001"), row("SZ:stock:300001")]
        items = project(clist(*bad, row(B)))
        self.assertEqual(items[:-1], [None] * len(bad))
        self.assertEqual(items[-1]["entity_id"], B)
        duplicate = clist(row(), row(B)).replace(b'"f2": 101', b'"f2": 103, "f2": 101', 1)
        self.assertIsNone(project(duplicate)[0])
        self.assertEqual(project(duplicate)[1]["entity_id"], B)

    def test_wrong_receipt_day_malformed_envelope_and_explicit_simulation_rejected(self):
        raw = clist(row())
        for bad in (raw.replace(b'"rc": 0', b'"rc": false'), raw.replace(b'"rc": 0', b'"rc": 0, "synthetic": true'),
                    raw.replace(b'"total": 1', b'"total": 0'), b'{}', b'not JSON'):
            with self.assertRaises(ValueError):
                project(bad)
        for kwargs in (dict(received="2026-07-06T10:00:00+08:00"), dict(received="2026-07-07T10:00:00"),
                       dict(ttl=True), dict(ttl=0), dict(kind="unsupported")):
            with self.assertRaises(ValueError):
                project(raw, **kwargs)

    def test_percentage_rounding_is_exact_and_rejects_extra_precision(self):
        valid = row(f18="96.00", f3="5.21", f2="101.00")
        prices = project(clist(valid, valid | {"f3": "5.2"}, valid | {"f3": "5.208"}))
        self.assertEqual(prices[0]["payload"]["price_cny_unadjusted"], Decimal("101.00"))
        self.assertEqual(prices[1:], [None, None])

    def test_cross_phase_future_and_expired_prints_cannot_be_retimed(self):
        at = ts("11:29:59")
        price = project(clist(row(at="11:29:58")), received=at)[0]
        self.assertEqual(parse_timestamp(price["payload"]["valid_until"]), phase_end(parse_timestamp(at)))
        for receipt, original in [("13:00:01", "11:29:59"), ("10:00:00", "10:00:01"),
                                  ("09:30:00", "09:25:00"), ("13:05:01", "12:59:59")]:
            self.assertEqual(project(clist(row(at=original)), received=ts(receipt), ttl=86400), [None])
        self.assertEqual(project(clist(row()), ttl=2), [None])
        for at in ("09:25:00", "12:00:00", "14:57:00", "15:00:00"):
            self.assertEqual(project(clist(row(at=at)), received=ts(at)), [])

    def test_tencent_and_sina_are_distinct_literal_records(self):
        for sina, name in [(True, "sina-quote"), (False, "tencent-quote")]:
            raw = text_row(sina=sina)
            bad = [{32: "03"}, {8: "0"}, {9: ""}, {30: ""}] if sina else [
                {2: "609999"}, {30: "20260707000000"}, {31: "-2"}, {32: "3.01"}, {37: "-"}, {6: "0"}]
            group = b"\r\n".join([text_row(sina=sina, patch=change) for change in bad] +
                                  [raw.replace(b"sz", b"sh"), b"\xff", raw])
            observations = project(group, name)
            self.assertEqual(observations[:-1], [None] * (len(bad) + 2))
            self.assertEqual(observations[-1]["payload"]["price_cny_unadjusted"], 102)
            self.assertEqual(observations[-1]["source_time"], ts("09:59:58"))
        star = "SH:stock:688001"
        raw = text_row(star, patch={6: "10000"}) + text_row(star)
        good, wrong_lots = project(raw, "tencent-quote", entities=[star])
        self.assertEqual(good["entity_id"], star)
        self.assertIsNone(wrong_lots)

    def test_exact_share_amount_conflict_never_reconstructs_lots_or_rounded_cash(self):
        snapshot, permit, now = session_fixture()
        star = "SH:stock:688001"
        stocks = permit["master"]["securities"]
        stocks[star] = dict(stocks[B])
        lots = project(clist(row(f6=990000)))
        rounded = project(text_row(star, patch={6: "10000", 37: "99"}), "tencent-quote", entities=[star])
        for amount, expected in (("990008.99", "冲突"), ("990009", "观察")):
            exact = project(text_row(sina=True, patch={9: amount}), "sina-quote")
            view = analyze_session(snapshot | dict(observations=exact + lots + rounded), permit, now)
            rows = {r["entity_id"]: r for r in view["rows"]}
            self.assertEqual([rows[k]["status"] for k in (A, star, B)], ["观察", "观察", expected])
            if expected == "冲突":
                self.assertIsNone(rows[B]["price"])

    def test_active_reader_consumes_first_receipt_then_fills_only_gaps(self):
        db = Path(self.enterContext(TemporaryDirectory())) / "quotes.sqlite"
        snapshot, permit, now = seed()
        snapshot.update(observations=[], focus=[])
        snapshot["refresh"].update(batch_size=3, limits=dict(event=1, focus=1, market=3))
        ingest_session(db, snapshot, permit, now)
        policy, clock, requests = controls(), Clock(), []

        def fetch(route, entities):
            requests.append((route, entities))
            name, raw = "eastmoney-clist", clist(row(at="09:59:46"), row(B, f124=None))
            if route == "fallback":
                self.assertEqual(public_session(db, clock(), False)["rows"][0]["price"], "101")
                name, raw = "tencent-quote", text_row(B) + text_row(C, patch={1: "合成丙"})
            return packets(name, raw, entities, DAY, BATCH, **policy[route], received=clock(), valid_seconds=30)

        result = refresh_source(db, policy, fetch, clock=clock)
        self.assertEqual(requests, [("primary", [A, B, C]), ("fallback", [B, C])])
        self.assertEqual((result["accepted"], result["rejected"]), (3, 1))
        rows = public_session(db, clock(), False)["rows"]
        self.assertEqual([r["price"] for r in rows], ["101", "102", "102"])
        self.assertEqual([r["fresh"] for r in rows], [False, True, True])
        self.assertEqual([r["source_time"] for r in rows], [ts("09:59:46"), ts("09:59:58"), ts("09:59:58")])

    def test_continuous_scan_requires_the_actual_quote_identity_volume_and_amount(self):
        folder = Path(self.enterContext(TemporaryDirectory()))
        baseline = folder / "history.sqlite"
        history(baseline)
        data, permit, _, other = simultaneous()
        data["focus"] = []
        permit["sources"].append("eastmoney")
        replies, calls = {}, []
        url = self.enterContext(feeds(replies, calls))
        plan = live_profile(url, data, permit)
        plan["intraday"]["signal_policy"] = permit["signal_policy"]
        plan["intraday"]["refresh"].update(batch_size=2, limits=dict(market=2, focus=2, event=1))
        plan["routes"]["primary"].update(format="eastmoney-clist", upstream="eastmoney", valid_seconds=60)
        plan["routes"]["moves"] = endpoint(url+"moves", "unit-quote", "unit-origin")
        replies["context"] = {k: permit[k] for k in ("calendar", "master", "market_roster")}
        replies["context"]["clock_samples"] = data["clock_samples"]
        move = wire(data["observations"][-1])
        screens = [wire(x["screen"]) for x in (data, other)]
        for screen in screens:
            screen["payload"].pop("known_at")
            for q in screen["payload"]["quotes"]["items"]:
                q.pop("observation_id")
                q.pop("received_time")
        common = dict(at="09:59:50", f18=10, f16=10, f17=10, f5=200_000, f6=200_000_100)
        first = row(A, **common, f14="合成0", f15="10.5", f2="10.4", f3=4)
        second = row(B, **common, f14="合成1", f15=11, f2=11, f3=10)
        for i, change in enumerate(({}, {"f14": "*ST合成0"}, {"f5": 100, "f6": 100_000},
                                    {"f6": 200_000_101}, {"f15": "10.6"})):
            with self.subTest(change=change):
                db = folder / f"trial-{i}.sqlite"
                copyfile(baseline, db)
                db.chmod(0o600)
                calls.clear()
                quotes = {A: first | change, B: second}
                replies["primary"] = lambda q: clist(*(quotes[k] for k in q["entity_id"]))
                replies["moves"] = [move]
                self.assertFalse(run(db, plan, clock=Clock("09:59:57"), once=True)["session"]["formal"])
                self.assertCountEqual([k for n, q in calls if n == "primary" for k in q["entity_id"]], [A, B])
                calls.clear()
                replies["moves"] = _canonical(screens).encode()
                clock = Clock("10:00:01")
                result = run(db, plan, clock=clock, once=True)["session"]
                self.assertIs(result["formal"], not change)
                self.assertEqual([n["state"] for n in pending(db, clock())], [] if change else ["待审核"])
                # Only a rejected identity can leave a price gap for the next tick.
                retried = [k for n, q in calls if n == "primary" for k in q["entity_id"]]
                self.assertTrue(not retried or "f14" in change and retried == [A], retried)
                self.assertNotIn("trade_detail", public_session(db, clock(), False)["rows"][0])
