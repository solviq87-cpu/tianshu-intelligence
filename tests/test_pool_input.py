"""End-to-end synthetic point-in-time pool packets, never a real universe."""
from datetime import datetime
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tools.verify_daily import _load
from tianshu.frontier_cli import write_models
import json

from tests.test_frontier import SCAN, SHAPE, DAY, training
from tests.test_workbench import fixture
from tianshu.archive import backup, save
from tianshu.pipeline import analyze, _fingerprint
from tianshu.pool_archive import _previous, public_pools

NOW = datetime.fromisoformat(DAY + "T16:00:00+08:00")


def record(day=DAY, *, models=False, next_day=None):
    data, ref, permit = fixture(day=day)
    stock, = data["evidence"]
    q, = data["observations"]
    entity = q["entity_id"]
    permit["sources"].extend(["unit-bars", "unit-partition"])
    permit["valid_until"] = "2027-12-30T15:00:00+08:00"
    q["payload"].update(close_cny_unadjusted=10, reference_close_cny=10)
    ref["closes"][entity] = ref["reference_closes"][entity] = 10
    stock.update(amount=10_000_000, turnover_pct=4)

    def packet(identity="CN:market:A", **values):
        return dict(schema_version=0, source="unit-bars", quality="available", entity_id=identity,
                    source_time=ref["session_close"], received_time=ref["as_of"], payload=dict(
                        entity_id=identity, batch_id=ref["batch_id"], trade_date=day, upstream="unit-partition",
                        evidence_ref="private-input", known_at=ref["as_of"], **values))

    stock["bar"] = packet(entity, open=10, high=11, low=9, close=10, limit_pct=10, float_cap_cny=5_000_000_000,
                          volume=1000000, upper_limit=11, lower_limit=9,
                          currency="CNY", volume_unit="share", price_basis="unadjusted")
    market = data["market"]
    del market["scores"]["breadthScore"]
    market["breadth"] = packet(universe_size=1, qualified_observed=1,
                               qualified_up=0, qualified_down=0, qualified_flat=1)
    if next_day:
        market["next_session"] = packet(calendar=[dict(trade_date=next_day, is_open=True)], securities={})
    if models:
        market["frontier"] = packet(universe=[entity], models={name: training(name) for name in (SCAN, SHAPE)})
    return data, ref, permit


def published():
    data, ref, permit = record()
    first = data["evidence"][0]["entity_id"]
    other = "SZ:stock:990098"
    q, stock = (deepcopy(data[k][0]) for k in ("observations", "evidence"))
    q["entity_id"] = q["payload"]["entity_id"] = other
    q["payload"]["close_cny_unadjusted"] = 11
    ref["closes"][other], ref["reference_closes"][other] = 11, 10
    stock["entity_id"] = stock["bar"]["entity_id"] = stock["bar"]["payload"]["entity_id"] = other
    stock["bar"]["payload"]["close"] = 11
    stock["name"] = "合成领涨股"
    data["observations"].append(q)
    data["evidence"].append(stock)
    master = permit["master"]["securities"]
    master[other] = master[first] | {"name": stock["name"]}
    market = data["market"]
    source = market["breadth"]
    source["payload"].update(universe_size=2, qualified_observed=2, qualified_up=1)

    def entries(*items):
        return dict(count=len(items), items=list(items))

    def issue(**fields):
        base = {k: source["payload"][k] for k in ("trade_date", "batch_id", "upstream",
                                                  "evidence_ref", "known_at", "entity_id")}
        return source | {"payload": dict(base, mode="historical", universe_count=2, observed_count=2,
                                         current_seals=entries(other), **fields)}

    sealed = dict(entity_id=other, streak=1)
    stages, picks = [], []
    for i, (quote, security) in enumerate(zip(data["observations"], data["evidence"])):
        entity, evidence = security["entity_id"], f"release-{i}"
        stages.append(dict(entity_id=entity, evidence_ref=evidence, stage="published"))
        picks.append(dict(entity_id=entity, name=security["name"], trade_date=DAY, evidence_ref=evidence,
                          quote_at=quote["source_time"], known_at=quote["source_time"], paths=["温和连阳"],
                          price_cny=ref["closes"][entity], score=75+i, can_open=True, risk_blocked=False,
                          evidence_complete=True, source_confirmed=True, tradable=True))
    market["system_picks"] = issue(stages=entries(*stages), candidates=entries(*picks))
    market["shortline"] = issue(previous_date=_previous(DAY), candidates=entries(
        dict(entity_id=first, streak=0), sealed), preselection=None, previous_seals=entries(), limit_down_count=0)
    market["preseal"] = issue(events=entries(*[
        dict(entity_id=other, kind=kind, at=DAY + "T" + hm + ":00+08:00", known_at=DAY + "T" + hm + ":01+08:00")
        for kind, hm in (("surge", "10:30"), ("seal", "11:00"))]))
    members = [dict(entity_id=k, main_inflow_cny=500000, main_pct=5, float_cap_cny=5_000_000_000)
               for k in (first, other)]
    market["catchup"] = issue(sectors=entries(dict(name=stock["sector"], main_inflow_cny=1000000,
                                                   seals=entries(sealed), members=entries(*members))))
    return data, ref, permit


def prepare_window(db):
    days = []
    day = DAY
    for _ in range(59):
        day = _previous(day)
        days.append(day)
    for day in reversed(days):
        data, ref, permit = record(day, next_day=DAY if day == days[0] else None)
        save(db, analyze(data, ref, NOW, permit), NOW)


def project(db, inputs):
    data, ref, permit = inputs
    run = analyze(data, ref, NOW, permit)
    save(db, run, NOW)
    row = run["rows"][0]
    return public_pools(db, NOW, False, row["signal_id"], row["snapshot_id"])


def training_inputs(db):
    days, day = [], DAY
    for _ in range(40):
        days.insert(0, day)
        day = _previous(day)
    for day in days:
        data, ref, permit = record(day)
        quote, evidence = data["observations"][0], data["evidence"][0]
        if day == DAY:
            quote["payload"]["close_cny_unadjusted"] = ref["closes"][quote["entity_id"]] = 11
            evidence["bar"]["payload"]["close"] = 11
            data["market"]["breadth"]["payload"].update(qualified_up=1, qualified_flat=0)
        else:
            evidence["bar"]["payload"]["high"] = 10
        save(db, analyze(data, ref, NOW, permit), NOW)
    return dict(mode="historical", start_date=days[0], end_date=days[-1], targets=[SCAN, SHAPE],
                authorization_refs=[permit["evidence_ref"]], training_permitted=True, training_ref="training-test",
                local_analysis_and_archive=True, valid_until=permit["valid_until"], evidence_ref="license-test")


class PoolInputTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "daily.sqlite"

    def test_only_explicit_complete_training_window_writes_a_new_private_result(self):
        grant = training_inputs(self.db)
        destination = self.db.with_suffix(".json")
        with patch("tianshu.frontier_cli._now", return_value=NOW):
            for changes in ({"training_permitted": False}, {"mode": "synthetic"},
                            {"authorization_refs": ["unrelated"]}, {"valid_until": NOW.isoformat()},
                            {"start_date": _previous(grant["start_date"])}):
                with self.assertRaises(ValueError):
                    write_models(self.db, grant | changes, destination)
                self.assertFalse(destination.exists())
            self.assertEqual(write_models(self.db, grant, destination), (40, 2))
            receipt = _load(destination)
            self.assertEqual(receipt["permission"], grant)
            self.assertEqual(len(receipt["inputs"]), 40)
            for model, n in ((SCAN, 38), (SHAPE, 9)):
                entry = receipt["models"][model]
                self.assertEqual(entry["totals"][:2], [n, 1])
                self.assertEqual(datetime.fromisoformat(entry["trained_at"]), NOW)
            with self.assertRaises(ValueError):
                write_models(self.db, grant, destination)
            self.assertEqual(_load(destination), receipt)

    def test_frozen_model_ranks_survive_backup_and_raw_counts_remain_local(self):
        prepare_window(self.db)
        inputs = record(models=True)
        data, ref, permit = inputs
        frozen, = analyze(data, ref, NOW, permit)["rows"]
        self.assertEqual(frozen["snapshot_id"], _fingerprint([data["observations"][0], data["evidence"][0],
                                                            data["market"]]))
        view = project(self.db, inputs)
        pools = {p["name"]: p for p in view["pools"]}
        self.assertEqual(len(pools), 22)
        row, = view["rows"]
        self.assertEqual(row["history_count"], 60)
        for name in (SCAN, SHAPE):
            self.assertEqual(pools[name]["state"], "ready")
            member, = pools[name]["members"]
            self.assertEqual(member["signal_id"], row["signal_id"])
            self.assertFalse(member["formal"])
        for private in ("private-input", "training_ref", "synthetic-model-evidence", "cells"):
            self.assertNotIn(private, json.dumps(view))
        restored = self.db.with_suffix(".copy")
        backup(self.db, restored)
        self.assertEqual(view, public_pools(restored, NOW, False, row["signal_id"], row["snapshot_id"]))

    def test_published_order_preseal_before_first_and_sector_membership(self):
        data, ref, permit = published()
        bad = deepcopy(data)
        bad["market"]["preseal"]["payload"]["current_seals"] = {"count": 0, "items": []}
        with self.assertRaises(ValueError):
            analyze(bad, ref, NOW, permit)
        missing = project(self.db.with_suffix(".unverified"), (data, ref, permit))
        self.assertEqual(next(p for p in missing["pools"] if p["name"] == "短线信号")["state"], "missing")
        project(self.db, record(_previous(DAY), next_day=DAY))
        view = project(self.db, (data, ref, permit))
        pools = {p["name"]: p for p in view["pools"]}
        self.assertEqual([r["entity_id"] for r in pools["系统精选"]["members"]],
                         ["SZ:stock:990098", "SZ:stock:990099"])
        self.assertEqual(pools["短线信号"]["state"], "ready")
        self.assertEqual([r["entity_id"] for r in pools["短线信号"]["members"]],
                         ["SZ:stock:990099", "SZ:stock:990098"])
        self.assertEqual(pools["封板前哨"]["warned_count"], 1)
        self.assertEqual(pools["补涨链"]["members"][0]["entity_id"], "SZ:stock:990099")
        self.assertFalse(pools["补涨链"]["members"][0]["formal"])
        self.assertNotIn("private-input", json.dumps(view))

    def test_missing_window_and_unlicensed_or_future_sources(self):
        data, ref, permit = record(models=True)
        packet = data["market"]["frontier"]
        packet["source"] = "unit-extra"
        with self.assertRaises(ValueError):
            analyze(data, ref, NOW, permit)
        permit["sources"].append(packet["source"])
        packet["payload"]["known_at"] = DAY + "T16:00:00+08:00"
        with self.assertRaises(ValueError):
            analyze(data, ref, NOW, permit)
        packet["payload"]["known_at"] = ref["as_of"]
        view = project(self.db, (data, ref, permit))
        self.assertTrue(all(p["state"] == "missing" for p in view["pools"] if p["name"] in (SCAN, SHAPE)))
