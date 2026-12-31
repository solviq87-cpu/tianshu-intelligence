"""End-to-end synthetic point-in-time pool packets, never a real universe."""
from datetime import datetime
from copy import deepcopy
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tools.verify_daily import _load
from tianshu.frontier_cli import write_models
import json

from tests.test_frontier import SCAN, SHAPE, DAY, training
from tests.test_workbench import fixture
from tianshu.archive import backup, list_runs, save
from tianshu.evidence import project_evidence
from tianshu.operations import verify_archive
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


def research_record(day, *, net=100, at="15:15", last=False):
    """Fictitious packet matching the shape of an authorised closing sample."""
    data, ref, permit = record(day)
    stock, = data["evidence"]
    entity = stock["entity_id"]
    market = data["market"]
    time = day + "T" + at + ":00+08:00"
    ref["as_of"] = market["known_at"] = stock["known_at"] = time
    permit["sources"].append("eastmoney")

    def packet(**fields):
        base = market["breadth"]
        proof = {k: base["payload"][k] for k in ("entity_id", "trade_date", "batch_id")}
        proof.update(fields, upstream="eastmoney", known_at=time, evidence_ref=_fingerprint([day, fields]))
        return dict(base, received_time=time, payload=proof)

    market["context"] = packet(indexes=[dict(name="上证综指", close=3000, prior=3000, amount_cny=None)],
                               membership_at=ref["session_close"], sector_sizes={stock["sector"]: 1})
    market["rotation"] = packet(previous_trade_date=None, index_roles={}, previous_streaks={},
        memberships=[], roles=[], etfs=[], flows=[dict(scope="stock", name=entity, net_cny=net,
                                                        estimated=True, basis="vendor-order-size-estimate")])
    if last:
        price = Decimal("10.6")
        data["observations"][0]["payload"]["close_cny_unadjusted"] = ref["closes"][entity] = price
        stock["bar"]["payload"].update(close=price, volume=2_000_000)
        stock["amount"] = 20_000_000
        market["breadth"]["payload"].update(qualified_up=1, qualified_flat=0)
        for k in ("volumeScore", "breakoutScore"):
            del stock["factors"][k]
    return data, ref, permit


def stock_packet(stock, **fields):
    bar = stock["bar"]
    proof = {k: bar["payload"][k] for k in (
        "entity_id", "trade_date", "batch_id", "known_at", "upstream", "evidence_ref")}
    return dict(bar, payload=dict(proof, **fields))


def public_window():
    """Fabricated continuous OHLCV, with a separate cash amount and no corporate actions."""
    days = [DAY]
    for _ in range(20):
        days.append(_previous(days[-1]))
    prior = 10
    for i, day in enumerate(reversed(days)):
        data, ref, permit = record(day)
        stock, = data["evidence"]
        entity = stock["entity_id"]
        close = Decimal(1000 + i*13 % 41) / 100
        shares = 1_000_000 + (i*i % 17) * 50_000
        ref["closes"][entity] = close
        ref["reference_closes"][entity] = prior
        data["observations"][0]["payload"].update(close_cny_unadjusted=close, reference_close_cny=prior)
        data["market"]["breadth"]["payload"].update(qualified_up=int(close > prior),
            qualified_down=int(close < prior), qualified_flat=int(close == prior))
        bar = stock["bar"]["payload"]
        for k in ("limit_pct", "lower_limit", "upper_limit"):
            del bar[k]
        bar.update(close=close, volume=shares)
        stock.update(amount=shares * 102 // 10,
                     adjustment=stock_packet(stock, method="cumulative_ratio", factor=1, base_date=days[-1],
                        previous_trade_date=_previous(day), covered_through=day, reference_close_cny=prior,
                        action="none"))
        yield data, ref, permit
        prior = close


def research_packet(stock, field, value, unit):
    return stock_packet(stock, field=field, value=value, unit=unit,
                        observed_at=stock["bar"]["source_time"], recorded_at=stock["known_at"])


def score_packet(stock, field, value, when="15:00:00"):
    at = stock["trade_date"] + "T" + when + "+08:00"
    proof = research_packet(stock, field, value, "score")
    proof.update(source_time=at, received_time=at)
    proof["payload"].update(observed_at=at, known_at=at, recorded_at=at)
    return proof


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


def mixed_scope():
    """Eight verified trades including ST, plus two separately evidenced non-trades."""
    data, ref, permit = published()
    market = data["market"]
    master = permit["master"]["securities"]
    first = data["evidence"][0]["entity_id"]
    stages = market["system_picks"]["payload"]["stages"]
    for i in range(6):
        key = f"SZ:stock:99008{i}"
        q, stock = (deepcopy(data[k][0]) for k in ("observations", "evidence"))
        q["entity_id"] = q["payload"]["entity_id"] = key
        stock["entity_id"] = stock["bar"]["entity_id"] = stock["bar"]["payload"]["entity_id"] = key
        stock.update(name=("ST合成" if i == 0 else f"合成{i}"), is_st=i == 0, sector="合成其他行业")
        if i == 0:
            stock["bar"]["payload"].update(high=Decimal("10.5"), upper_limit=Decimal("10.5"),
                                           low=Decimal("9.5"), lower_limit=Decimal("9.5"), limit_pct=5)
        master[key] = dict(master[first], name=stock["name"], is_st=stock["is_st"], sector=stock["sector"])
        ref["closes"][key] = ref["reference_closes"][key] = 10
        data["observations"].append(q)
        data["evidence"].append(stock)
        stages["items"].append(dict(entity_id=key, stage="excluded", evidence_ref=f"test-stage-{i}"))
        stages["count"] += 1
    master["SZ:stock:990086"] = dict(master[first], name="合成停牌", trade_status="suspended", tradable=False)
    master["SZ:stock:990087"] = dict(master[first], name="合成无成交", trade_status="no_trade", tradable=False,
                                     volume_shares=0, amount_cny=0, evidence_ref="test-zero")
    market["breadth"]["payload"].update(universe_size=10, qualified_observed=8, qualified_flat=7)
    for k in ("system_picks", "shortline", "preseal", "catchup"):
        market[k]["payload"].update(universe_count=10, observed_count=8)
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
            evidence["amount"] = 9_999_999  # At least one share traded at the 9 yuan low.
        save(db, analyze(data, ref, NOW, permit), NOW)
    return dict(mode="historical", start_date=days[0], end_date=days[-1], targets=[SCAN, SHAPE],
                authorization_refs=[permit["evidence_ref"]], training_permitted=True, training_ref="training-test",
                local_analysis_and_archive=True, valid_until=permit["valid_until"], evidence_ref="license-test")


class PoolInputTests(TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = Path(folder.name) / "daily.sqlite"

    def previous(self, count, **options):
        days = []
        day = DAY
        for _ in range(count):
            day = _previous(day)
            days.append(day)
        for day in reversed(days):
            data, ref, permit = research_record(day, **options)
            save(self.db, analyze(data, ref, NOW, permit, db=self.db), NOW)

    def test_public_measurements_are_frozen_from_one_unbroken_price_and_volume_basis(self):
        import math
        import statistics
        from tests.test_study import study_fixture
        from tianshu.study import public_studies, save_study

        inputs = list(public_window())
        prices, shares, amounts = [], [], []
        for i, (data, ref, permit) in enumerate(inputs):
            if i == 20:
                backup(self.db, self.db.with_name("twenty.db"))
            stock, = data["evidence"]
            prices.append(float(stock["bar"]["payload"]["close"]))
            shares.append(stock["bar"]["payload"]["volume"])
            amounts.append(stock["amount"])
            run = analyze(data, ref, NOW, permit, db=self.db)
            save(self.db, run, NOW)
            row, = run["rows"]
            pool = public_pools(self.db, NOW, False, row["signal_id"], row["snapshot_id"])
            measures = pool["rows"][0]["research_values"]
            if i < 20:
                self.assertIn("不足", measures["reason"])
        returns = [b/a-1 for a, b in zip(prices, prices[1:])]
        logs = [math.log1p(b/a) for a, b in zip(shares, shares[1:])]
        weighted = [abs(r)*v for r, v in zip(returns, shares[1:])]
        expected = dict(
            qlib_cord20=statistics.correlation(returns, logs),
            qlib_vsumd20=(shares[-1]-shares[0])/sum(abs(b-a) for a,b in zip(shares,shares[1:])),
            qlib_wvma20=statistics.stdev(weighted)/statistics.mean(weighted),
            amihud_illiq20_rmb=statistics.mean(abs(r)/v for r, v in zip(returns, amounts[1:])),
            qlib_sumd20=(prices[-1]-prices[0])/sum(abs(b-a) for a,b in zip(prices,prices[1:])))
        self.assertEqual(measures["last_date"], DAY)
        self.assertEqual(measures["first_date"], inputs[0][0]["market"]["trade_date"])
        self.assertEqual(set(expected), {x["key"] for x in measures["values"]})
        for x in measures["values"]:
            self.assertTrue(math.isclose(float(x["value"]), expected[x["key"]], rel_tol=1e-12), x)
        _, spec, grant = study_fixture()
        spec.update(start_date=DAY, end_date=DAY, horizons=[1], conditions=[])
        spec["calendar"].update(known_at=ref["as_of"], days={DAY: True})
        grant.update(start_date=DAY, through_date=DAY, valid_until=permit["valid_until"])
        key, _, _ = save_study(self.db, spec, grant, NOW)
        report = public_studies(self.db, NOW, False, key)
        day, = report["evaluation"]["daily"]
        self.assertEqual(day["measurement_coverage"], [
            dict(name=v["name"], measured=1, mature=0, executable=0) for v in measures["values"]])
        self.assertFalse(report["evaluation"]["weights_changed"])
        self.assertEqual(verify_archive(self.db)["runs"], 21)

        for case in ("no-adjustment", "dividend", "factor", "provider", "upstream", "amount", "late"):
            with self.subTest(case=case):
                db = self.db.with_name(case + ".db")
                backup(self.db.with_name("twenty.db"), db)
                data, ref, permit = deepcopy(inputs[-1])
                stock, = data["evidence"]
                if case == "no-adjustment":
                    del stock["adjustment"]
                elif case == "dividend":
                    stock["adjustment"]["payload"]["action"] = "dividend"
                elif case == "factor":
                    stock["adjustment"]["payload"]["factor"] = 2
                elif case == "provider":
                    stock["bar"]["source"] = "unit-local"
                elif case == "upstream":
                    stock["bar"]["payload"]["upstream"] = "unit-local"
                elif case == "amount":
                    del stock["amount"]
                else:
                    stock["adjustment"]["payload"]["known_at"] = DAY + "T15:08:00.001+08:00"
                    with self.assertRaisesRegex(ValueError, "时点"):
                        analyze(data, ref, NOW, permit, db=db)
                    continue
                run = analyze(data, ref, NOW, permit, db=db)
                save(db, run, NOW)
                new, = run["rows"]
                proof = public_pools(db, NOW, False, new["signal_id"], new["snapshot_id"])["rows"][0]
                if case == "amount":
                    values = proof["research_values"]["values"]
                    self.assertEqual([x["key"] for x in values if x["value"] is None], ["amihud_illiq20_rmb"])
                    self.assertEqual([v["value"] for v in values if v["value"] is not None],
                        [v["value"] for v in measures["values"] if v["key"] != "amihud_illiq20_rmb"])
                elif case == "factor":
                    self.assertNotIn("derived", new)
                    self.assertEqual(proof["history_count"], 1)
                    self.assertIn("不足", proof["research_values"]["reason"])
                else:
                    self.assertIn("口径", proof["research_values"]["reason"])
                    for field in ("signal_id", "rules", "risk", "status"):
                        self.assertEqual(new[field], row[field])

    def test_playbooks_are_observations_in_the_original_pool_review_and_study_only(self):
        from tests.test_study import study_fixture
        from tianshu.review import public_reviews
        from tianshu.study import public_studies, save_study

        self.previous(26)
        data, ref, permit = research_record(DAY, last=True)
        stock, = data["evidence"]
        original, = analyze(data, ref, NOW, permit, db=self.db)["rows"]
        stock["research"] = [score_packet(stock, "moneyPersistenceScore", 70),
                              score_packet(stock, "fundFlowScore", 65)]
        with self.assertRaisesRegex(ValueError, "资金强度"):
            analyze(data, ref, NOW, permit, db=self.db)
        stock["research"][-1] = score_packet(stock, "fundFlowScore", 80)
        run = analyze(data, ref, NOW, permit, db=self.db)
        save(self.db, run, NOW)
        row, = run["rows"]
        for field in ("signal_id", "status", "rules", "risk", "reasons"):
            self.assertEqual(row[field], original[field])
        view = public_pools(self.db, NOW, False, row["signal_id"], row["snapshot_id"])
        self.assertEqual(len(view["pools"]), 22)
        detail, = view["rows"]
        self.assertEqual(detail["history_count"], 27)
        facts = {(f["group"], f["name"]): f["hit"] for f in detail["patterns"]}
        self.assertTrue(facts["研究战法", "平台放量突破"])
        self.assertFalse(facts["研究", "平台突破"])
        self.assertTrue(facts["研究", "资金持续性"] and facts["研究战法", "资金持续性"])
        review = public_reviews(self.db, NOW, False)[0]["rows"][0]
        self.assertTrue({"资金持续性", "战法 · 资金持续性", "战法 · 平台放量突破"} <= set(review["research"]))
        _, spec, grant = study_fixture()
        spec.update(start_date=DAY, end_date=DAY, horizons=[1], conditions=[])
        spec["calendar"].update(known_at=ref["as_of"], days={DAY: True})
        grant.update(start_date=DAY, through_date=DAY, valid_until=permit["valid_until"])
        key, _, _ = save_study(self.db, spec, grant, NOW)
        report = public_studies(self.db, NOW, False, key)
        factors = [f for f in report["evaluation"]["factors"] if f["name"] == "资金持续性"]
        self.assertEqual({(f["group"], f["hits"]) for f in factors}, {("研究", 1), ("研究战法", 1)})
        self.assertTrue(all(f["gain_pct"] is None for f in factors))
        self.assertEqual(verify_archive(self.db)["runs"], 27)

    def test_extended_research_coverage_weights_and_clock_do_not_change_a_daily_decision(self):
        names = ("sectorHeatScore", "leaderStrengthScore", "auctionQualityScore", "sealQualityScore",
                 "resealScore", "promotionScore", "moneyPersistenceScore", "chipConcentrationScore",
                 "overheadSupplyScore", "roeQualityScore", "cashflowQualityScore", "valuationSafetyScore",
                 "marketBreadthScore", "sentimentCycleScore", "lowVolatilityScore")
        cases = (
            ("all", 15, Decimal("56.83"), None, "42.34", "53.93"),
            ("partial", 5, 40, 100, "100.00", None),
            ("strong", 6, 40, 100, "100.00", "52.00"),
            ("weak", 6, 45, 0, "0.00", "36.00"),
            ("no-base", 6, None, 55, "55.00", None),
            ("expired", 6, 60, 55, "55.00", None),
            ("blocked", 6, 40, 100, "100.00", "52.00"),
        )
        for name, count, baseline, value, expected, comparison in cases:
            with self.subTest(name=name):
                db = self.db.with_name(name + ".db")
                data, ref, permit = record()
                stock, = data["evidence"]
                if name == "blocked":
                    stock["factors"]["riskScore"] = 85
                before, = analyze(data, ref, NOW, permit)["rows"]
                stock["research"] = [score_packet(stock, field, 10 + 5*i if value is None else value, "14:53:00")
                                     for i, field in enumerate(names[:count])]
                if name == "expired":
                    stock["research"][0] = score_packet(stock, names[0], 99, "14:52:59.999")
                if baseline is not None:
                    stock["research"].append(score_packet(stock, "ensemble_score", baseline))
                run = analyze(data, ref, NOW, permit)
                save(db, run, NOW)
                row, = run["rows"]
                self.assertEqual([row[k] for k in ("status", "rules", "reasons", "risk")],
                                 [before[k] for k in ("status", "rules", "reasons", "risk")])
                self.assertEqual(row["status"], "blocked" if name == "blocked" else "eligible")
                query = NOW, False, row["signal_id"], row["snapshot_id"]
                pool = public_pools(db, *query)
                scores = pool["rows"][0]["extended"]
                self.assertEqual((scores["average"], scores["comparison"]), (expected, comparison))
                self.assertEqual(len(scores["values"]), count - int(name == "expired"))
                self.assertEqual(len(scores["values"]) + len(scores["missing"]), 15)
                self.assertNotIn("private-", str(scores))
                if name == "all":
                    self.assertEqual([Decimal(v["score"]) for v in scores["values"]], list(range(10, 81, 5)))
                    copy = db.with_suffix(".backup")
                    backup(db, copy)
                    self.assertEqual(public_pools(copy, *query), pool)

    def test_local_volume_uses_the_same_decisions_as_research_and_cannot_cross_archives(self):
        self.previous(60)
        data, ref, permit = research_record(DAY, last=True)
        # A verified close may use the exchange code. An unsuffixed code
        # or a Shenzhen security with the same number is never this index.
        from tianshu.pool_archive import _research_observations
        index, = data["market"]["context"]["payload"]["indexes"]
        for label in ("000001", "000001.SZ", "399001.SZ", "上证 综指", "000001.sh"):
            index["name"] = label
            self.assertIsNone(_research_observations(data["market"], ref["as_of"])[0])
        index["name"] = "000001.SH"
        baseline = analyze(data, ref, NOW, permit)["rows"][0]
        self.assertEqual(baseline["status"], "observe")
        current = analyze(data, ref, NOW, permit, db=self.db)
        row, = current["rows"]
        self.assertEqual(row["derived"]["volume_ratio"]["value"], "2")
        self.assertNotEqual(row["snapshot_id"], baseline["snapshot_id"])
        self.assertTrue(next(r for r in row["rules"] if r["name"] == "突破")["hit"])
        self.assertEqual(row["status"], "eligible")
        with self.assertRaisesRegex(ValueError, "量比原件"):
            save(self.db.with_name("empty.sqlite"), current, NOW)
        changed = deepcopy(current)
        changed["rows"][0]["derived"]["volume_ratio"]["value"] = "3"
        with self.assertRaisesRegex(ValueError, "快照"):
            project_evidence(changed)
        save(self.db, current, NOW)
        pool = public_pools(self.db, NOW, False, row["signal_id"], row["snapshot_id"])
        rules = {r["name"]: r for r in pool["rows"][0]["patterns"] if r["group"] == "研究"}
        for name in ("相对强弱RS", "资金持续性", "量价齐升"):
            self.assertIs(rules[name]["hit"], True, rules[name])
        self.assertIsNone(next(r for r in pool["rows"][0]["patterns"]
                               if r["group"] == "研究战法" and r["name"] == "资金持续性")["hit"])
        self.assertEqual(verify_archive(self.db)["runs"], 61)
        save(self.db, analyze(data, ref, NOW, permit, db=self.db), NOW)
        data["evidence"][0]["volume_ratio"] = 3
        with self.assertRaisesRegex(ValueError, "量比.*冲突"):
            analyze(data, ref, NOW, permit, db=self.db)

    def test_trend_borrows_only_the_same_verified_three_day_scan_window(self):
        days = [DAY]
        partial = self.db.with_name("no-amount.sqlite")
        daily = self.db.with_name("funds.sqlite")
        gap = self.db.with_name("funds-gap.sqlite")
        for _ in range(94):
            days.insert(0, _previous(days[0]))
        for day in days:
            data, ref, permit = record(day)
            stock, = data["evidence"]
            entity = stock["entity_id"]
            bar = stock["bar"]["payload"]
            bar.update(high=Decimal("10.04"), low=Decimal("9.96"))
            if day != DAY:
                if day in days[-3:-1]:
                    for db in (daily, partial, gap):
                        if day == days[-3]:
                            backup(self.db, db)
                        with patch.dict(stock):
                            if db == partial and day == days[-3]:
                                del stock["amount"]
                            if db != gap or day != days[-2]:
                                net = -500_000 if day == days[-3] else 100_000
                                stock["pattern_inputs"] = stock_packet(
                                    stock, sector=stock["sector"], values=dict(main_inflow_cny=net))
                            save(db, analyze(data, ref, NOW, permit, db=db), NOW)
                save(self.db, analyze(data, ref, NOW, permit, db=self.db), NOW)
        price = Decimal("10.30")
        data["observations"][0]["payload"]["close_cny_unadjusted"] = ref["closes"][entity] = price
        bar.update(high=price, close=price)
        market = data["market"]
        source = market["breadth"]
        source["payload"].update(qualified_up=1, qualified_flat=0)
        base = {k: source["payload"][k] for k in ("trade_date", "batch_id", "upstream",
                                                  "evidence_ref", "known_at", "entity_id")}
        funds = [dict(trade_date=d, main_net_cny=100_000, big_net_cny=100_000, super_net_cny=0) for d in days[-3:]]
        raw = dict(entity_id=entity, listed_on="2020-01-02", float_cap_cny=5_000_000_000,
                   main_pct=1, main_inflow_cny=100_000, funds=funds)
        market["system_picks"] = dict(source, payload=dict(
            base, mode="historical", universe_count=1, observed_count=1,
            current_seals=dict(count=0, items=[]),
            raw_scan=dict(model_state="cold", universe=dict(count=1, items=[raw]))))

        def check(name, origin=None):
            db = self.db.with_name(name + ".sqlite")
            backup(origin or self.db, db)
            run = analyze(data, ref, NOW, permit, db=db)
            save(db, run, NOW)
            row, = run["rows"]
            result = public_pools(db, NOW, False, row["signal_id"], row["snapshot_id"])
            trend = next(r for r in result["rows"][0]["patterns"] if r["name"] == "趋势轨道")
            pool = next(p for p in result["pools"] if p["name"] == "趋势轨道")
            return trend, pool

        # The same closing field can be frozen with each day's actual bar.
        # No scan or wash is required, but neither can be contradicted or bypassed.
        values = dict(main_inflow_cny=100_000)
        packet = stock_packet(stock, sector=stock["sector"], values=values)
        with patch.dict(stock, pattern_inputs=packet), patch.dict(market):
            with patch.dict(market["system_picks"]["payload"]["raw_scan"]["universe"], count=2):
                trend, _ = check("funds-partial-scan", daily)
                self.assertIsNone(trend["hit"])
            with (patch.dict(funds[0], main_net_cny=-400_000), patch.dict(funds[1], main_net_cny=0),
                  self.assertRaisesRegex(ValueError, "逐日主力净额冲突")):
                check("funds-disagree", daily)
            del market["system_picks"]
            trend, pool = check("funds-negative", daily)
            self.assertIs(trend["hit"], False)
            self.assertIn("三日主力净额 -300000 元", trend["reasons"][1])
            self.assertEqual((pool["state"], pool["members"]), ("ready", []))
            with patch.dict(values, main_inflow_cny=400_000):
                trend, _ = check("funds-zero", daily)
                self.assertIs(trend["hit"], False)
            with patch.dict(values, main_inflow_cny=500_000):
                trend, pool = check("funds-positive", daily)
                self.assertEqual((trend["hit"], trend["flow_rank"]), (True, 10))
                self.assertFalse(pool["members"][0]["formal"])
            with (patch.dict(values, main_inflow_3d_cny=1), self.assertRaisesRegex(ValueError, "净入汇总")):
                check("funds-conflict", daily)
            with (patch.dict(values, main_inflow_cny=-10_000_001), self.assertRaisesRegex(ValueError, "超出当日成交额")):
                check("funds-amount", daily)
            trend, _ = check("funds-no-cash", partial)
            self.assertIsNone(trend["hit"])
            for key, origin, override in (("gap", gap, {}), ("source", daily, {"source": "unit-partition"}),
                                          ("upstream", daily, {"payload": dict(packet["payload"], upstream="unit-bars")})):
                with patch.dict(packet, override):
                    trend, _ = check("funds-" + key + "-fallback", origin)
                    self.assertIn("当日主力净额 100000 元", trend["reasons"][1])

        with patch.dict(stock, pattern_inputs=stock_packet(
                stock, sector=stock["sector"], values={"main_inflow_3d_cny": 300_001})):
            with self.assertRaisesRegex(ValueError, "净入汇总"):
                check("prior-claim")
            self.assertEqual(len(list_runs(self.db.with_name("prior-claim.sqlite"), NOW)), 94)
        with patch.dict(funds[0], trade_date=days[-4]), self.assertRaisesRegex(ValueError, "资金窗口"):
            check("misdated")
        with patch.dict(raw, listed_on=days[-42]), self.assertRaisesRegex(ValueError, "上市日期"):
            check("before-listing")
        with (patch.dict(raw, listed_on="2027-03-03"),
              patch.dict(market["system_picks"]["payload"]["raw_scan"], model_state="learning"),
              self.assertRaisesRegex(ValueError, "上市日期")):
            check("future-listing")
        with patch.dict(market["system_picks"]["payload"]["raw_scan"]["universe"], count=2):
            trend, pool = check("missing")
            self.assertIsNone(trend["hit"])
            self.assertEqual(pool["state"], "missing")
        with patch.dict(funds[0], main_net_cny=-500_000, big_net_cny=-500_000):
            trend, pool = check("negative")
            self.assertIs(trend["hit"], False, trend)
            self.assertIn("三日主力净额 -300000 元", trend["reasons"][1])
            self.assertFalse(pool["members"])
            for label in ("main_inflow_cny", "main_inflow_3d_cny"):
                with patch.dict(stock, pattern_inputs=stock_packet(
                        stock, sector=stock["sector"], values={label: 100_000})):
                    trend, pool = check(label, partial)
                    self.assertIsNone(trend["hit"])
                    self.assertEqual((pool["state"], pool["members"]), ("missing", []))
        del bar["float_cap_cny"]
        trend, pool = check("verified")
        self.assertIs(trend["hit"], True, trend)
        self.assertEqual(trend["flow_rank"], 30)
        self.assertEqual([m["entity_id"] for m in pool["members"]], [entity])
        self.assertFalse(pool["members"][0]["formal"])
        # A small dividend can leave the reference price at the same cent.
        # The raw scan and trend still cannot join the two price bases.
        action = stock_packet(stock, method="cumulative_ratio", factor=Decimal("1.0001"),
                              base_date=days[0], previous_trade_date=days[-2], covered_through=DAY,
                              reference_close_cny=10, action="dividend")
        with patch.dict(stock, adjustment=action):
            trend, pool = check("dividend")
            self.assertIsNone(trend["hit"])
            self.assertEqual((pool["state"], pool["members"]), ("missing", []))

        # The same three daily amounts can already be in the wash receipt.
        # Check individual days even when the sum and today's flow agree.
        bar["float_cap_cny"] = 5_000_000_000
        flows = [dict(trade_date=d, main_net_cny=100_000) for d in days[-10:]]
        stock["wash"] = stock_packet(stock, sector=stock["sector"], sector_hot=False, negative_news=False,
            market_mean_pct=3, main_pct=1, main_net_cny=100_000, big_net_cny=100_000, super_net_cny=0,
            flow_history=flows)
        with (patch.dict(flows[-3], main_net_cny=0), patch.dict(flows[-2], main_net_cny=200_000),
              self.assertRaisesRegex(ValueError, "逐日主力净额冲突")):
            check("conflicting-days")
        with patch.dict(market["system_picks"]["payload"]["raw_scan"]["universe"], count=2):
            trend, _ = check("incomplete-with-wash")
            self.assertIsNone(trend["hit"])
        del market["system_picks"]
        trend, pool = check("wash-only")
        self.assertEqual((trend["hit"], trend["flow_rank"]), (True, 30))
        self.assertFalse(pool["members"][0]["formal"])
        with patch.dict(stock["wash"]["payload"], flow_history=[]):
            trend, _ = check("wash-today")
            self.assertIn("当日主力净额 100000 元", trend["reasons"][1])
        stock["pattern_inputs"] = stock_packet(stock, sector=stock["sector"], values={"main_inflow_cny": 100_000})
        for net in (-200_000, -500_000):
            with patch.dict(flows[-3], main_net_cny=net):
                trend, pool = check(f"wash-{net}")
                self.assertIs(trend["hit"], False)
                self.assertEqual((pool["state"], pool["members"]), ("ready", []))
        trend, pool = check("wash-missing-amount", partial)
        self.assertIsNone(trend["hit"])
        self.assertEqual((pool["state"], pool["members"]), ("missing", []))
        with (patch.dict(stock["pattern_inputs"]["payload"]["values"], main_inflow_3d_cny=1),
              self.assertRaisesRegex(ValueError, "三日净入冲突")):
            check("wash-conflict")

    def test_early_flows_are_not_observations_and_rename_breaks_volume_chain(self):
        self.previous(5, at="15:09")
        data, ref, permit = research_record(DAY, last=True)
        stock, = data["evidence"]
        identity = permit["master"]["securities"][stock["entity_id"]]
        with patch.dict(stock, name="合成更名"), patch.dict(identity, name="合成更名"):
            row, = analyze(data, ref, NOW, permit, db=self.db)["rows"]
            self.assertNotIn("derived", row)
            self.assertEqual(row["status"], "observe")
        current = analyze(data, ref, NOW, permit, db=self.db)
        save(self.db, current, NOW)
        row, = current["rows"]
        pool = public_pools(self.db, NOW, False, row["signal_id"], row["snapshot_id"])
        rules = {r["name"]: r for r in pool["rows"][0]["patterns"] if r["group"] == "研究"}
        self.assertIsNone(rules["资金持续性"]["hit"])
        self.assertIsNone(rules["相对强弱RS"]["hit"])

    def test_short_window_uses_the_same_volume_and_return_in_both_paths(self):
        self.previous(5)
        data, ref, permit = research_record(DAY, last=True)
        stock, = data["evidence"]
        stock["amount"] = 10_000_000
        stock["bar"]["payload"]["volume"] = 1_000_000

        for ratio, change in ((2, 6), (1, 5)):
            stock["research"] = [research_packet(stock, "volume_ratio", ratio, "ratio"),
                                 research_packet(stock, "daily_return_pct", change, "percent")]
            run = analyze(data, ref, NOW, permit, db=self.db)
            self.assertEqual(run["rows"][0]["derived"]["volume_ratio"]["value"], "1")
            with self.subTest(ratio=ratio, change=change), self.assertRaisesRegex(ValueError, "冲突"):
                save(self.db, run, NOW)
        del stock["research"]
        run = analyze(data, ref, NOW, permit, db=self.db)
        save(self.db, run, NOW)
        row, = run["rows"]
        pool = public_pools(self.db, NOW, False, row["signal_id"], row["snapshot_id"])
        result = next(r for r in pool["rows"][0]["patterns"] if r["name"] == "量价齐升")
        self.assertIs(result["hit"], False)
        self.assertIn("（6，满足）", result["reasons"][0])
        self.assertIn("（1.0000，未满足）", result["reasons"][1])

    def test_price_rules_use_their_own_window_and_reject_contradictory_supplements(self):
        days = [DAY]
        for _ in range(20):
            days.append(_previous(days[-1]))
        for day in reversed(days[1:]):
            data, ref, permit = research_record(day)
            data["evidence"][0]["bar"]["payload"]["high"] = Decimal("10.5")
            save(self.db, analyze(data, ref, NOW, permit, db=self.db), NOW)

        data, ref, permit = research_record(DAY, last=True)
        stock, = data["evidence"]
        price = Decimal("10.4")
        data["observations"][0]["payload"]["close_cny_unadjusted"] = ref["closes"][stock["entity_id"]] = price
        stock["bar"]["payload"].update(close=price, low=10)
        stock["amount"] = 21_000_000
        for field, claim, unit in (("close_location", "0.9", "ratio"),
                                   ("close_over_prior_20_high", "1.05", "ratio"),
                                   ("ma5_over_10", "0.9", "ratio"), ("rsi14", "30", "score"),
                                   ("drawdown_20_pct", "-18", "percent")):
            stock["research"] = [research_packet(stock, field, Decimal(claim), unit)]
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "冲突"):
                save(self.db, analyze(data, ref, NOW, permit, db=self.db), NOW)

        data, ref, permit = research_record(DAY, last=True)
        stock, = data["evidence"]
        for split in (True, False):
            with self.subTest(split=split):
                db = self.db
                if split:
                    db = self.db.with_suffix(".split")
                    backup(self.db, db)
                    stock["adjustment"] = stock_packet(
                        stock, method="cumulative_ratio", factor=1, base_date=DAY, previous_trade_date=days[1],
                        covered_through=DAY, reference_close_cny=10, action="dividend")
                else:
                    del stock["adjustment"]
                run = analyze(data, ref, NOW, permit, db=db)
                save(db, run, NOW)
                row, = run["rows"]
                pool = public_pools(db, NOW, False, row["signal_id"], row["snapshot_id"])
                rules = {p["name"]: p for p in pool["rows"][0]["patterns"]}
                self.assertTrue(rules["换手承接"]["hit"])
                self.assertIsNone(rules["MACD转强"]["hit"])
                self.assertIs(rules["均线多头"]["hit"], None if split else True)
                self.assertIs(rules["超跌修复"]["hit"], None if split else False)
                self.assertIs(rules["平台突破"]["hit"], None if split else True)
                self.assertIs(rules["箱体收盘突破"]["hit"], None if split else False)
                self.assertIs(rules["N字反转"]["hit"], None if split else False)
                self.assertEqual("缺少证据" in rules["平台突破"]["reasons"][0], split)

    def test_native_szse_traded_price_window_does_not_require_invented_exact_shares(self):
        from tests.test_workbench import exchange_fixture, measured_fixture

        days = [DAY]
        for _ in range(26):
            days.append(_previous(days[-1]))
        for day in reversed(days):
            # All receipts are fictional but go through the real native
            # close parser, archive and public pool projection.
            inputs = measured_fixture() if day == DAY else exchange_fixture("SZSE")
            data, ref, permit = json.loads(json.dumps(inputs).replace("2026-07-07", day))
            stock, = data["evidence"]
            if day != DAY:
                q = data["observations"][0]["raw_close"]["data"]
                q.update(now="10", close="10", delta="0", high="10.1", low="9.9",
                         amountAhT=1000, picupdata=[["15:00", "10"], ["15:30", "10"]])
                ref["closes"][stock["entity_id"]] = 10
            else:
                stock["measurements"]["volume_ratio"]["payload"]["volume_ratio"] = Decimal("1.6")
                unmeasured = self.db.with_name("without-shares.sqlite")
                backup(self.db, unmeasured)
            run = analyze(data, ref, NOW, permit, db=self.db)
            save(self.db, run, NOW)
        row, = run["rows"]
        self.assertNotIn("derived", row)  # no exact-share ratio synthesized
        pool = public_pools(self.db, NOW, False, row["signal_id"], row["snapshot_id"])
        item, = pool["rows"]
        self.assertEqual(item["history_count"], 27)
        rules = {p["name"]: p for p in item["patterns"]}
        self.assertTrue(rules["均线多头"]["hit"])
        self.assertTrue(rules["MACD转强"]["hit"])
        self.assertIs(rules["超跌修复"]["hit"], False)
        self.assertIsNone(rules["动量加速"]["hit"])  # complete OHLCV still required
        self.assertTrue(rules["平台突破"]["hit"])
        self.assertTrue(rules["量价齐升"]["hit"])

        # Same native receipts without independent turnover, ratio or scores.
        from tianshu.review import public_reviews
        data, ref, permit = json.loads(json.dumps(exchange_fixture("SZSE")).replace("2026-07-07", DAY))
        data["evidence"][0].pop("factors")
        data["market"].pop("scores")
        run = analyze(data, ref, NOW, permit, db=unmeasured)
        save(unmeasured, run, NOW)
        row, = run["rows"]
        self.assertEqual(row["status"], "observe")
        self.assertNotIn("derived", row)
        pool = public_pools(unmeasured, NOW, False, row["signal_id"], row["snapshot_id"])
        rules = {p["name"]: p["hit"] for p in pool["rows"][0]["patterns"]}
        self.assertIsNone(rules["平台突破"])
        self.assertIsNone(rules["量价齐升"])
        review, = public_reviews(unmeasured, NOW, False)[0]["rows"]
        self.assertEqual(review["signal_id"], row["signal_id"])
        self.assertFalse(review["candidate"])
        self.assertIn("均线多头", review["research"])
        self.assertIn("MACD转强", review["research"])

    def test_explicit_zero_or_missing_share_claim_is_rejected_at_raw_bar_entry(self):
        for value in (0, None):
            data, ref, permit = research_record(_previous(DAY))
            stock, = data["evidence"]
            stock["bar"]["payload"]["volume"] = value
            stock["amount"] = 0
            stock["research"] = [research_packet(
                stock, "close_over_prior_20_high", Decimal("1.05"), "ratio")]
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "成交股数"):
                save(self.db, analyze(data, ref, NOW, permit, db=self.db), NOW)
        self.assertFalse(self.db.exists())

    def test_industry_width_is_complete_dated_and_independent_of_the_concept(self):
        from tests.test_rotation import D, E, analyzed_linkage, linkage_fixture
        raw, _ = linkage_fixture(fading=True)
        # Only D and E advanced. They form a complete concept but only 2/6 of their industry.
        raw["rotation_evidence"]["memberships"][0].update(members=[D, E], size=2)
        raw["rotation_evidence"]["flows"] = []
        original = analyzed_linkage(raw)
        ref, data = json.loads(original["frozen_inputs"], parse_float=Decimal)
        now = datetime.fromisoformat(ref["as_of"])
        d = next(e for e in data["evidence"] if e["entity_id"] == D)
        d["research"] = [research_packet(d, "sector_relative_return_20_pct", 5, "percent"),
                         research_packet(d, "sector_strength_change", 10, "score")]
        for claim in (100, Decimal("33.34")):
            d["research"].append(research_packet(d, "sector_breadth_pct", claim, "percent"))
            with self.subTest(claim=claim), self.assertRaisesRegex(ValueError, "冲突"):
                save(self.db, analyze(data, ref, now), now)
            d["research"].pop()
        for case in ("partial", "stale", "concept", "complete", "industry", "published"):
            db = self.db.with_suffix("." + case)
            current = deepcopy(data)
            packet = current["market"]["context"]["payload"]
            if case == "partial":
                packet["sector_sizes"]["甲组"] = 7
            elif case == "stale":
                packet["membership_at"] = "2026-07-07T15:00:00+08:00"
            elif case in ("concept", "industry"):
                del current["market"]["context"]
                if case == "industry":
                    groups = current["market"]["rotation"]["payload"]["memberships"]
                    members = [s["entity_id"] for s in current["evidence"] if s["sector"] == "甲组"]
                    groups.append(dict(groups[0], kind="industry", name="甲组", members=members, size=len(members)))
            elif case == "published":
                entry = next(e for e in current["evidence"] if e["entity_id"] == D)
                entry["research"].append(research_packet(d, "sector_breadth_pct", Decimal("33.33"), "percent"))
            run = analyze(current, ref, now)
            save(db, run, now)
            row = next(r for r in run["rows"] if r["entity_id"] == D)
            pool = public_pools(db, now, True, row["signal_id"], row["snapshot_id"])
            item = next(r for r in pool["rows"] if r["signal_id"] == row["signal_id"])
            rule = next(r for r in item["patterns"] if r["name"] == "行业轮动")
            with self.subTest(case=case):
                if case in ("complete", "industry", "published"):
                    self.assertIs(rule["hit"], False)
                    self.assertIn("2/6", rule["reasons"][2])
                else:
                    self.assertIsNone(rule["hit"])

    def test_industry_price_counts_reach_fourteen_without_a_reported_role_or_mean(self):
        from tests.test_rotation import A, analyzed_linkage, linkage_fixture
        for case in ("full", "unpriced", "partial", "conflict", "no_index", "flat_index"):
            with self.subTest(case=case):
                raw, _ = linkage_fixture(fading=case in ("no_index", "flat_index"))
                original = analyzed_linkage(raw)
                ref, data = json.loads(original["frozen_inputs"], parse_float=Decimal)
                now = datetime.fromisoformat(ref["as_of"])
                stock = next(e for e in data["evidence"] if e["entity_id"] == A)
                if case == "unpriced":
                    # Other checks still show four closes at their upper limit,
                    # but the full count is unproven when any limit is missing.
                    del data["evidence"][5]["bar"]["payload"]["upper_limit"]
                if case == "partial":
                    data["market"]["context"]["payload"]["sector_sizes"]["甲组"] += 1
                if case in ("conflict", "flat_index"):
                    values = {"sector_limit_count": 2} if case == "conflict" else {"sector_pct": 0}
                    stock["pattern_inputs"] = stock_packet(stock, sector=stock["sector"], values=values)
                db = self.db.with_suffix("." + case)
                run = analyze(data, ref, now)
                save(db, run, now)
                row = next(r for r in run["rows"] if r["entity_id"] == A)
                group = public_pools(db, now, True, row["signal_id"], row["snapshot_id"])
                detail = next(r for r in group["rows"] if r["signal_id"] == row["signal_id"])
                rules = {r["name"]: r for r in detail["patterns"]}
                self.assertEqual(rules["板块效应"]["hit"], {"full": True, "flat_index": False}.get(case))
                reason, = rules["板块效应"]["reasons"]
                if case == "full":
                    self.assertIn("6 只中收盘涨停 4 只", reason)
                    self.assertIn("板块涨幅缺证", reason)
                if case == "conflict":
                    self.assertIn("冲突", reason)
                if case == "no_index":
                    self.assertIn("收盘涨停 0 只", reason)
                # Price-only evidence establishes neither a queue nor a seal amount.
                self.assertIsNone(rules["首板"]["hit"])
                self.assertIsNone(rules["首板封单"]["hit"])

    def test_industry_width_uses_integer_counts_before_display_rounding(self):
        from tianshu.research_rules import research
        data, ref, permit = research_record(DAY)
        stock, = data["evidence"]
        row, = analyze(data, ref, NOW, permit)["rows"]
        proofs = [research_packet(stock, "sector_relative_return_20_pct", 1, "percent"),
                  research_packet(stock, "sector_strength_change", 1, "score"),
                  research_packet(stock, "sector_breadth_pct", 60, "percent")]
        # Both widths display 60.00%. Only the exact 3/5 reaches the threshold.
        for counts, expected in (((2401, 4002), False), ((3, 5), True)):
            rules = research(row, [], proofs, DAY, NOW, industry_counts=counts)
            self.assertIs(next(r for r in rules if r["name"] == "行业轮动")["hit"], expected)

    def test_nontrading_names_do_not_disappear_or_count_as_flat_in_industry_width(self):
        for size in (1, 2):
            data, ref, permit = research_record(DAY, last=True)
            stock, = data["evidence"]
            roster = permit["master"]["securities"]
            roster["SZ:stock:990098"] = dict(roster[stock["entity_id"]], name="合成停牌股",
                                              trade_status="suspended", tradable=False)
            data["market"]["breadth"]["payload"]["universe_size"] = 2
            data["market"]["context"]["payload"]["sector_sizes"][stock["sector"]] = size
            pool = project(self.db.with_suffix(f".scope{size}"), (data, ref, permit))
            rule = next(r for r in pool["rows"][0]["patterns"] if r["name"] == "行业轮动")
            self.assertIn("缺少证据", rule["reasons"][2])

    def test_reported_ratio_and_measurement_cannot_disagree_with_research_without_history(self):
        for key in ("volume_ratio", "measurements"):
            data, ref, permit = research_record(DAY, last=True)
            stock, = data["evidence"]
            stock[key] = 1 if key == "volume_ratio" else {"volume_ratio": stock_packet(stock, volume_ratio=1)}
            stock["research"] = [stock_packet(stock, field="volume_ratio", unit="ratio", value=2,
                                              observed_at=ref["session_close"], recorded_at=ref["as_of"])]
            run = analyze(data, ref, NOW, permit, db=self.db)
            with self.subTest(key=key), self.assertRaisesRegex(ValueError, "量比.*冲突"):
                save(self.db, run, NOW)
            stock.pop("research")
            run = analyze(data, ref, NOW, permit, db=self.db)
            archive = self.db.with_name(key + ".sqlite")
            save(archive, run, NOW)
            row, = run["rows"]
            pool = public_pools(archive, NOW, False, row["signal_id"], row["snapshot_id"])
            result = next(r for r in pool["rows"][0]["patterns"] if r["name"] == "量价齐升")
            self.assertIs(result["hit"], False)

    def test_reference_chain_must_agree_with_the_verified_adjustment_dates(self):
        for position in (0, 2):
            days = [DAY]
            for _ in range(5):
                days.append(_previous(days[-1]))
            db = self.db.with_name(str(position) + ".sqlite")
            for day in reversed(days):
                data, ref, permit = research_record(day, last=day == DAY)
                if day == days[position]:
                    stock, = data["evidence"]
                    stock["adjustment"] = stock_packet(
                        stock, method="cumulative_ratio", factor=1, base_date=days[-1],
                        previous_trade_date=days[position+2], covered_through=day, reference_close_cny=10, action="none")
                run = analyze(data, ref, NOW, permit, db=db)
                save(db, run, NOW)
            self.assertNotIn("derived", run["rows"][0])
            self.assertEqual(run["rows"][0]["status"], "observe")

    def test_permissions_limit_new_daily_calculations_and_their_use_not_original_reviews(self):
        days = [DAY]
        for _ in range(5):
            days.append(_previous(days[-1]))
        for day in reversed(days[1:]):
            data, ref, permit = research_record(day)
            data["mode"] = permit["mode"] = "daily"
            permit["valid_until"] = DAY + "T15:16:00+08:00"
            now = datetime.fromisoformat(ref["as_of"])
            save(self.db, analyze(data, ref, now, permit, db=self.db), now)
        data, ref, permit = research_record(DAY, last=True)
        data["mode"] = permit["mode"] = "daily"
        fresh = analyze(data, ref, datetime.fromisoformat(ref["as_of"]), permit, db=self.db)
        boundary = datetime.fromisoformat(DAY + "T15:16:00+08:00")
        self.assertEqual(fresh["rows"][0]["status"], "eligible")
        self.assertEqual(datetime.fromisoformat(fresh["expires_at"]), boundary)
        with self.assertRaisesRegex(ValueError, "量比原件"):
            save(self.db, fresh, boundary)
        stale = analyze(data, ref, boundary, permit, db=self.db)
        self.assertNotIn("derived", stale["rows"][0])
        self.assertEqual(stale["rows"][0]["status"], "observe")
        save(self.db, stale, boundary)
        row, = stale["rows"]
        pool = public_pools(self.db, boundary, False, row["signal_id"], row["snapshot_id"])
        flow = next(p for p in pool["rows"][0]["patterns"] if p["group"] == "研究" and p["name"] == "资金持续性")
        self.assertIsNone(flow["hit"])
        self.assertEqual(verify_archive(self.db)["runs"], 6)

    def test_research_rounds_shares_only_after_verifying_a_short_window(self):
        self.previous(5)
        data, ref, permit = research_record(DAY, last=True)
        stock, = data["evidence"]
        stock["amount"] = 14_999_900
        stock["bar"]["payload"]["volume"] = 1_499_990
        stock["factors"].update(trendScore=60, relativeStrengthScore=75)
        stock["research"] = [stock_packet(stock, field="volume_ratio", value=Decimal("1.49999"),
                                          unit="ratio", observed_at=ref["session_close"], recorded_at=ref["as_of"])]
        run = analyze(data, ref, NOW, permit, db=self.db)
        save(self.db, run, NOW)
        row, = run["rows"]
        self.assertEqual(row["derived"]["volume_ratio"]["value"], "1.49999")
        self.assertFalse(next(r for r in row["rules"] if r["name"] == "突破")["hit"])
        pool = public_pools(self.db, NOW, False, row["signal_id"], row["snapshot_id"])
        result = next(r for r in pool["rows"][0]["patterns"] if r["name"] == "量价齐升")
        self.assertIs(result["hit"], True)
        self.assertIn("（1.5000，满足）", result["reasons"][1])

    def test_corporate_action_in_the_share_window_withholds_both_ratios(self):
        self.previous(5)
        data, ref, permit = research_record(DAY, last=True)
        stock, = data["evidence"]
        stock["adjustment"] = stock_packet(
            stock, method="cumulative_ratio", factor=1, base_date=DAY, previous_trade_date=_previous(DAY),
            covered_through=DAY, reference_close_cny=10, action="dividend")
        run = analyze(data, ref, NOW, permit, db=self.db)
        save(self.db, run, NOW)
        row, = run["rows"]
        self.assertNotIn("derived", row)
        pool = public_pools(self.db, NOW, False, row["signal_id"], row["snapshot_id"])
        result = next(r for r in pool["rows"][0]["patterns"] if r["name"] == "量价齐升")
        self.assertIsNone(result["hit"])
        self.assertIn("缺少证据", result["reasons"][1])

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

    def test_only_proven_non_trades_are_outside_the_scanned_rows(self):
        inputs = mixed_scope()
        view = project(self.db, inputs)
        saved, = list_runs(self.db, NOW)
        self.assertEqual((saved["breadth"]["qualified_observed"], saved["breadth"]["universe_size"]), (8, 10))
        self.assertEqual([v["reason"] for v in saved["excluded"]], ["停牌", "全天无成交"])
        self.assertEqual(next(r for r in saved["rows"] if r["name"] == "ST合成")["status"], "blocked")
        pools = {p["name"]: p for p in view["pools"]}
        self.assertEqual([r["entity_id"] for r in pools["系统精选"]["members"]],
                         ["SZ:stock:990098", "SZ:stock:990099"])
        self.assertEqual(pools["封板前哨"]["warned_count"], 1)
        self.assertEqual(pools["补涨链"]["state"], "ready")
        self.assertEqual(pools["短线信号"]["state"], "missing")  # No previous trading day evidence.
        for issue in ("omit-st", "partial", "shrink", "overcount", "direction"):
            data, ref, permit = deepcopy(inputs)
            packet = data["market"]["system_picks"]["payload"]
            if issue == "omit-st":
                packet["stages"]["items"].pop(2)
                packet["stages"]["count"] -= 1
            elif issue == "partial":
                packet["observed_count"] = 7
            elif issue == "shrink":
                packet["universe_count"] = 8
            elif issue == "overcount":
                packet["observed_count"] = 10
            else:
                data["market"]["breadth"]["payload"].update(qualified_flat=6, qualified_down=1)
                with self.assertRaisesRegex(ValueError, "涨跌方向"):
                    analyze(data, ref, NOW, permit)
                continue
            result = project(self.db.with_suffix("." + issue), (data, ref, permit))
            self.assertEqual(next(p for p in result["pools"] if p["name"] == "系统精选")["state"], "missing")
        # Display labels cannot authorise a smaller scanned set at archive time.
        data, ref, permit = inputs
        for issue in ("duplicate", "replace-st", "request-failed", "unknown", "nonzero", "clear-st", "remove"):
            run = analyze(data, ref, NOW, permit)
            if issue == "duplicate":
                run["excluded"][1] = run["excluded"][0]
            elif issue == "replace-st":
                run["excluded"][1].update(entity_id="SZ:stock:990080", name="ST合成")
            elif issue == "request-failed":
                run["excluded"][1].update(reason="请求失败")
            elif issue == "clear-st":
                next(r for r in run["rows"] if r["name"] == "ST合成")["status"] = "eligible"
            elif issue == "remove":
                del run["excluded"]
                run["breadth"]["universe_size"] = 8
            else:
                evidence = json.loads(run["session_evidence"])
                stock = evidence[1]["securities"]["SZ:stock:990087"]
                stock.update({"trade_status": "unknown"} if issue == "unknown" else {"volume_shares": 1})
                run["session_evidence"] = json.dumps(evidence)
            with self.subTest(issue=issue), self.assertRaises(ValueError):
                save(self.db.with_suffix("." + issue), run, NOW)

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
