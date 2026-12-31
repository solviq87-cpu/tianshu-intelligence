"""Same-batch integration on invented historical records and a local SQLite copy."""
from copy import deepcopy
from decimal import Decimal
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.test_auction import example as auction_example
from tests.test_momentum import fixture as momentum_example, listed, at
from tests.test_pool_input import record, published, DAY, NOW, project, prepare_window, stock_packet
from tests.test_frontier import training, SCAN
from tianshu.archive import backup, list_runs, save
from tianshu.pipeline import analyze, _canonical, _fingerprint
from tianshu.pool_archive import _previous
from tianshu.session_store import ingest_session

KEY = "SZ:stock:009999"


def state_record(day):
    data, ref, permit = json.loads(_canonical(list(record(day))).replace("SZ:stock:990099", KEY),
                                   parse_float=Decimal)
    stock = data["evidence"][0]
    stock.update(amount=300_000_000)
    stock["bar"]["payload"].update(volume=30_000_000)
    return data, ref, permit


def issue(inputs, **values):
    data, ref, _ = inputs
    base = data["market"]["breadth"]
    receipt = {k: base["payload"][k] for k in ("trade_date", "batch_id", "upstream",
                                               "evidence_ref", "known_at", "entity_id")}
    n = len(data["observations"])
    return dict(base, source_time=ref["as_of"], payload=dict(receipt, universe_count=n, observed_count=n,
                mode=data["mode"], current_seals=listed([])) | values)


def reserve_inputs():
    inputs = published()
    data, ref, _ = inputs
    market = data["market"]
    base = market["catchup"]["payload"]
    first, other = ref["closes"].keys()
    group, = base["sectors"]["items"]
    members = [dict(v, streak=i, pct=10*i) for i, v in enumerate(group["members"]["items"])]
    market["reserve"] = issue(inputs, snapshot_at=ref["session_close"], current_seals=base["current_seals"],
        sectors=listed([dict(name=group["name"], pct=5, members=listed(members), main_inflow_cny=1_000_000)]))
    model = issue(inputs)
    for k in ("mode", "universe_count", "observed_count", "current_seals"):
        del model["payload"][k]
    model["payload"].update(universe=[first, other], models={SCAN: training(SCAN)})
    market["frontier"] = model
    return inputs


def with_tracking(day, previous=None):
    inputs = state_record(day)
    data, ref, _ = inputs
    stock = data["evidence"][0]
    stamp, sector = ref["as_of"], stock["sector"]
    beginning = dict(kind="continue" if previous else "origin", evidence_ref="private-index",
                     previous_digest=previous, known_at=stamp)
    fund = dict(sector=sector, code="A1", net_cny=6_000_000, seals=[], source_time=stamp, received_time=stamp,
                method="vendor-order-size-estimate")
    data["market"]["wash_pool"] = issue(inputs, sector_funds=listed([fund]), continuity=beginning,
        source_order=listed([dict(entity_id=KEY, sector=sector, pct=0)]))
    flows = []
    for _ in range(10):
        flows.insert(0, dict(trade_date=day, main_net_cny=6_000_000))
        day = _previous(day)
    proof = {k: stock["bar"]["payload"][k] for k in ("trade_date", "batch_id", "upstream",
                                                     "evidence_ref", "known_at", "entity_id")}
    stock["wash"] = dict(stock["bar"], source_time=stamp, payload=dict(proof, market_mean_pct=0, sector=sector,
        sector_hot=True, negative_news=False, main_pct=2, main_net_cny=6_000_000, super_net_cny=1_000_000,
        big_net_cny=5_000_000, flow_history=flows))
    return inputs


def combined(inputs):
    data, ref, grant = inputs
    stock = data["evidence"][0]
    opening = Decimal("10.2")
    stock["bar"]["payload"]["open"] = opening
    scope = dict(trade_date=DAY, batch_id=ref["batch_id"], mode=data["mode"])
    master = dict(grant["master"], known_at=at("09:00:00"), securities={KEY: dict(
        name=stock["name"], sector=stock["sector"], trade_status="active", is_st=False, tradable=True,
        reference_close_cny=10, limit_up_cny=11, limit_down_cny=9)})
    permit = dict(grant, master=master, calendar=dict(grant["calendar"], known_at=at("09:00:00"),
                  phase="开盘撮合", ordinary_session=True, rules_version="local"))
    match = dict(schema_version=0, entity_id=KEY, quality="available", source="unit-bars",
        source_time=at("09:25:00"), received_time=at("09:25:01"), payload=dict(
            trade_date=DAY, batch_id=ref["batch_id"], entity_id=KEY, kind="matched", phase="开盘撮合",
            reference_close_cny=10, price_cny_unadjusted=opening, evidence_ref="private-opening",
            upstream="unit-partition", valid_until=at("09:30:00")))
    tape = dict(scope, as_of=at("09:27:00"), observations=[match])
    from tianshu.session import market_phase
    from datetime import datetime
    permit["calendar"]["phase"] = market_phase(datetime.fromisoformat(tape["as_of"]))

    def tied(original, fields):
        p = original["payload"]
        source = _canonical({k: p[k] for k in fields})
        details = json.loads(source.replace("SH:stock:600000", KEY).replace("样本行业", stock["sector"])
                             .replace("样本板块", stock["sector"]), parse_float=Decimal)
        return issue(inputs, **details)

    from tianshu.auction import AUCTION_FIELDS
    from tianshu.momentum import MOMENTUM_FIELDS
    _, auction, _, _ = auction_example(n=1)
    data["market"]["auction"] = receipt = tied(auction, AUCTION_FIELDS)
    a = receipt["payload"]
    a["opening"]["items"][0]["observation_id"] = _fingerprint(match)
    a["sectors"]["items"][0]["flows"][-1]["main_net_cny"] = 6_000_000
    _, momentum, _ = momentum_example(n=1)
    data["market"]["momentum"] = receipt = tied(momentum, MOMENTUM_FIELDS)
    receipt["payload"]["quotes"]["items"][0].update(name=stock["name"], open_cny=opening)
    return tape, permit


def prepared(db):
    day = _previous(DAY)
    days = []
    for _ in range(58):
        day = _previous(day)
        days.insert(0, day)
    for i, day in enumerate(days):
        data, ref, grant = state_record(day)
        prior, price = (Decimal("9.9"), 10) if i % 2 else (10, Decimal("9.9"))
        data["observations"][0]["payload"].update(close_cny_unadjusted=price, reference_close_cny=prior)
        ref["closes"][KEY], ref["reference_closes"][KEY] = price, prior
        data["evidence"][0]["bar"]["payload"].update(close=price, upper_limit=prior*Decimal("1.1"),
            lower_limit=prior*Decimal(".9"), high=Decimal("10.8"))
        data["market"]["breadth"]["payload"].update(qualified_flat=0, qualified_up=i%2, qualified_down=1-i%2)
        save(db, analyze(data, ref, NOW, grant), NOW)
    original = project(db, with_tracking(_previous(DAY)))
    inputs = with_tracking(DAY, original["wash_digest"])
    tape, rights = combined(inputs)
    ingest_session(db, tape, rights, NOW)
    return inputs


class IntegratedStateTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "local.sqlite"

    def test_common_closing_facts_and_dual_projections(self):
        prepare_window(self.db)
        inputs = reserve_inputs()
        bad = deepcopy(inputs)
        bad[0]["market"]["catchup"]["payload"]["sectors"]["items"][0]["main_inflow_cny"] = 321
        with self.assertRaises(ValueError):
            project(self.db, bad)
        view = project(self.db, inputs)
        for name in ("蓄势池", "补涨链"):
            pool, = [p for p in view["pools"] if p["name"] == name]
            self.assertEqual(pool["state"], "ready", pool["reason"])
            self.assertEqual(pool["members"][0]["entity_id"], "SZ:stock:990099")

    def test_matching_auction_intraday_and_verified_tracking_lineage(self):
        inputs = prepared(self.db)
        fork = deepcopy(inputs)
        fork[0]["market"]["wash_pool"]["payload"]["continuity"]["previous_digest"] = "a"*64
        with self.assertRaises(ValueError):
            project(self.db, fork)
        with self.assertRaises(ValueError):
            project(self.db, with_tracking(DAY))
        intraday = deepcopy(inputs)
        intraday[0]["market"]["momentum"]["payload"]["quotes"]["items"][0]["volume_shares"] = 31_000_000
        with self.assertRaisesRegex(ValueError, "盘中量额"):
            project(self.db, intraday)
        restored = self.db.with_suffix(".copy")
        backup(self.db, restored)
        view = project(restored, inputs)
        self.assertEqual(view, project(self.db, inputs))
        for name in ("洗盘观察", "竞价共振", "盘中动量"):
            pool, = [p for p in view["pools"] if p["name"] == name]
            self.assertEqual(pool["state"], "ready", pool["reason"])
            if name != "洗盘观察":
                self.assertEqual(pool["members"][0]["entity_id"], KEY)
                self.assertFalse(pool["members"][0]["formal"])
        self.assertEqual(len(view["wash_digest"]), 64)
        for key in ("wash_journal", "private-index", "private-opening", "private-input",
                    "source_digest", "evidence_ref", "flow_history"):
            self.assertNotIn(key, json.dumps(view))

    def test_closing_cap_and_turnover_use_only_receipts_available_at_each_scan(self):
        from tests.test_relay import prepare
        for route, title, inputs in (("relay", "一进二", prepare), ("auction", "竞价共振", prepared)):
            base = self.db.with_suffix("." + route)
            data, ref, grant = inputs(base)
            stock, = data["evidence"]
            del stock["factors"], data["market"]["scores"]
            ref["as_of"] = data["market"]["known_at"] = stock["known_at"] = at("15:41:00")
            scan = data["market"][route]
            scan.update(source_time=at("15:35:00"), received_time=at("15:35:01"))
            scan["payload"]["known_at"] = at("15:35:01")
            cap = stock["bar"]["payload"].pop("float_cap_cny")
            extra = stock_packet(stock, float_cap_cny=cap, value_basis="exact", trading_scope="full_day")
            extra.update(source="unit-extra", source_time=at("15:30:00"), received_time=at("15:30:01"))
            extra["payload"].update(upstream="unit-extra-origin", known_at=at("15:35:00"))
            grant["sources"].extend(["unit-extra", "unit-extra-origin"])
            stock["measurements"] = dict(float_cap_cny=extra)
            late = at("15:35:00.000001")
            cases = ("split", "late", "download", "late_bar", "total", "conflict")
            if route == "relay":
                cases += ("direct", "late_rate", "late_direct", "rate_download", "rate_duplicate")
            for case in cases:
                with self.subTest(route=route, case=case):
                    db = base.with_suffix("." + route + case)
                    backup(base, db)
                    sample = deepcopy(data)
                    item, = sample["evidence"]
                    proof = item["measurements"]["float_cap_cny"]
                    if case == "direct":
                        item["known_at"] = at("15:35:00")
                    elif route == "relay" and case != "late_direct":
                        rate = stock_packet(item, turnover_pct=item["turnover_pct"])
                        if case != "rate_duplicate":
                            del item["turnover_pct"]
                        rate["payload"]["known_at"] = late if case == "late_rate" else at("15:35:00")
                        if case == "rate_download":
                            sample["decision_at"] = ref["as_of"]
                            rate["received_time"] = late
                        item["measurements"]["turnover_pct"] = rate
                    if case == "late":
                        proof["payload"]["known_at"] = late
                    if case == "download":
                        sample["decision_at"] = ref["as_of"]
                        proof["received_time"] = late
                    if case == "late_bar":
                        del item["measurements"]["float_cap_cny"]
                        item["bar"]["payload"].update(float_cap_cny=cap, known_at=late)
                    if case == "total":
                        proof["payload"]["total_cap_cny"] = proof["payload"].pop("float_cap_cny")
                        item["measurements"]["total_cap_cny"] = item["measurements"].pop("float_cap_cny")
                    if case == "conflict":
                        item["bar"]["payload"]["float_cap_cny"] = cap + 1
                        with self.assertRaisesRegex(ValueError, "市值"):
                            project(db, (sample, ref, grant))
                        continue
                    view = project(db, (sample, ref, grant))
                    pool, = [p for p in view["pools"] if p["name"] == title]
                    if route == "relay":
                        self.assertEqual(list_runs(db, NOW)[0]["rows"][0]["turnover"], "4")
                    if case in ("split", "direct", "rate_duplicate"):
                        self.assertEqual(pool["state"], "ready", pool["reason"])
                        member, = pool["members"]
                        self.assertEqual((member["entity_id"], member["formal"], member["status"]),
                                         (KEY, False, "observe"))
                        self.assertNotIn("float_cap_cny", list_runs(db, NOW)[0]["rows"][0]["bar"])
                    else:
                        self.assertEqual((pool["state"], pool["members"]), ("missing", []))
