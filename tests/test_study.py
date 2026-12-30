"""Join fabricated local records through the same archive and research path."""
from datetime import datetime, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest

from tests.test_events import event_fixture, revision
from tests.test_workbench import fixture
from tianshu.archive import backup, list_runs, save
from tianshu.events import ingest_events
from tianshu.outcomes import evaluate_outcomes
from tianshu.pipeline import analyze
from tianshu.study import public_studies, save_study


def study_fixture():
    batches = []
    start = "2020-01-02"
    days = {f"2020-01-0{i}": i not in (4, 5) for i in range(2, 7)}
    proof = dict(source="unit-local", evidence_ref="private-condition")
    conditions = []
    for day, prior, price in ((start, 99, 100), ("2020-01-03", 100, 100), ("2020-01-06", 100, 105)):
        data, ref, permit = fixture(day=day)
        q, = data["observations"]
        entity = q["entity_id"]
        q["payload"].update(reference_close_cny=prior, close_cny_unadjusted=price)
        ref["closes"][entity] = price
        ref["reference_closes"][entity] = prior
        batches.append((data, ref, permit))
        if day != start:
            conditions.append(dict(proof, entity_id=entity, trade_date=day, known_at=ref["as_of"],
                                   corporate_action=False, limit="none", trade_status="traded",
                                   buyable=True, sellable=True))
    spec = dict(mode="historical", start_date=start, end_date=start, horizons=[1, 2, 3],
                calendar=dict(proof, known_at=batches[0][1]["as_of"], days=days), conditions=conditions,
                costs=dict(buy_bps=3, sell_bps=8, slippage_bps=5, stress_bps=10),
                evaluation=dict(train_days=2, test_days=1, min_samples=1, min_folds=2,
                                shift_points=2, correlation_pct=90, baseline="eligible"))
    grant = dict(mode="historical", start_date=start, through_date=max(days), sources=["unit-local"],
                 evidence_ref="private-test-scope", valid_until=permit["valid_until"],
                 local_analysis_and_archive=True)
    return batches, spec, grant


def add_adjustment(data, ref, permit, previous, *, action="none", factor=1):
    permit["sources"].extend(["unit-bars", "unit-index"])
    stock, = data["evidence"]
    entity = stock["entity_id"]
    stock["adjustment"] = dict(schema_version=0, quality="available", source="unit-bars", entity_id=entity,
        source_time=ref["session_close"], received_time=ref["as_of"], payload=dict(
            entity_id=entity, batch_id=ref["batch_id"], trade_date=stock["trade_date"], upstream="unit-index",
            evidence_ref="test-data", known_at=ref["as_of"], method="cumulative_ratio", factor=factor,
            base_date="2020-01-02", previous_trade_date=previous, covered_through=stock["trade_date"],
            reference_close_cny=ref["reference_closes"][entity], action=action))


class StudyTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.db = Path(directory.name) / "trial.db"
        batches, self.spec, self.grant = study_fixture()
        self.now = datetime.fromisoformat("2020-01-06T16:00:00+08:00")
        for data, ref, permit in batches:
            save(self.db, analyze(data, ref, self.now, permit), self.now)

    def test_roll_forward_only_uses_labels_available_before_the_holdout(self):
        from copy import deepcopy
        from tests.test_evaluation import experiment, NOW
        seeds, spec = experiment()
        spec["mode"] = "daily"
        names = {"0": "SZ:stock:990099", "1": "SZ:stock:990088"}
        spec["conditions"] = [dict(c, entity_id=names[c["entity_id"][-1]]) for c in spec["conditions"]
                              if c["entity_id"][-1] in names]
        grant = dict(mode="daily", start_date=spec["start_date"], through_date=max(spec["calendar"]["days"]),
                     sources=["unit-local"], evidence_ref="scope-test", valid_until="2020-02-01T15:00:00+08:00",
                     local_analysis_and_archive=True)
        for deferred in (False, True):
            db = self.db.with_name(f"timing-{deferred}.sqlite")
            for i, seed in enumerate(seeds):
                data, ref, permit = fixture("daily", day=seed["trade_date"])
                q, = data["observations"]
                stock, = data["evidence"]
                second, other = deepcopy(stock), deepcopy(q)
                second.update(entity_id=names["1"], name="合成乙")
                second["factors"]["trendScore"] = 0
                other["entity_id"] = other["payload"]["entity_id"] = names["1"]
                data["evidence"].append(second)
                data["observations"].append(other)
                master = permit["master"]["securities"]
                master[names["1"]] = dict(master[names["0"]], name="合成乙")
                for quote, prior, price in ((q, 99+i, 100+i), (other, 100, 100)):
                    quote["payload"].update(reference_close_cny=prior, close_cny_unadjusted=price)
                    ref["closes"][quote["entity_id"]] = price
                    ref["reference_closes"][quote["entity_id"]] = prior
                now = datetime.fromisoformat(ref["as_of"])
                run = analyze(data, ref, now, permit)
                if deferred and i == 3:
                    held = run
                    continue
                save(db, run, now)
                if deferred and i == 4:
                    save(db, held, now.replace(minute=22))
            key, _, _ = save_study(db, spec, grant, NOW)
            report = public_studies(db, NOW, False, key)
            factor = next(x for x in report["evaluation"]["factors"] if x["name"] == "趋势")
            self.assertEqual(factor["folds"][0]["late"], 2 if deferred else 0)
            self.assertEqual(factor["state"], "不可判定" if deferred else "可比较")
            if deferred:
                late = [r for r in report["outcomes"]["rows"] if r["trade_date"] == held["trade_date"]]
                self.assertEqual([r["execution"] for r in late], ["blocked", "blocked"])
                self.assertTrue(all(r["net_pct"] is None for r in late))
                self.assertTrue(all("留档" in r["reason"] for r in late))
                self.assertEqual(save_study(db, spec, grant, NOW)[:2], (key, False))
                backup(db, db.with_suffix(".backup"))

    def test_contradictory_adjustment_cannot_yield_a_mature_no_action_label(self):
        for n, change in enumerate((dict(factor=2), dict(previous_trade_date="2020-01-02"), {})):
            db = self.db.with_name(f"adjustment-{n}.sqlite")
            batches, spec, grant = study_fixture()
            previous = "2019-12-31"
            for data, ref, permit in batches:
                add_adjustment(data, ref, permit, previous)
                previous = data["market"]["trade_date"]
                if previous == "2020-01-06":
                    data["evidence"][0]["adjustment"]["payload"].update(change)
                save(db, analyze(data, ref, self.now, permit), self.now)
            key, _, _ = save_study(db, spec, grant, self.now)
            results = public_studies(db, self.now, False, key)["outcomes"]["rows"]
            self.assertEqual(results[0]["state"], "mature")
            two = results[1]
            if change:
                self.assertEqual((two["state"], two["observed_pct"], two["net_pct"]), ("unknown", None, None))
                self.assertIn("复权", two["reason"])
            else:
                self.assertEqual((two["state"], two["net_pct"]), ("mature", "4.77970252"))

    def test_adjacent_reports_separate_new_decisions_maturity_and_executable_samples(self):
        def publish(spec):
            key, _, _ = save_study(self.db, spec, self.grant, self.now)
            return public_studies(self.db, self.now, False, key)

        # The same timestamp must retain insertion order, including after backup.
        first = publish(self.spec | {"conditions": self.spec["conditions"][:-1]})
        self.assertIn("尚无上期", first["changes"]["reason"])
        complete = publish(self.spec)
        delta = complete["changes"]
        self.assertEqual((delta["added_signals"], delta["newly_mature"], delta["included"],
                          delta["excluded"]), (0, 1, 1, 0))
        extended = self.spec | {"end_date": "2020-01-06"}
        delta = publish(extended)["changes"]
        self.assertEqual((delta["added_signals"], delta["newly_mature"], delta["included"]),
                         (2, 1, 0))  # Two decisions, not six horizon labels.
        buy, sell = self.spec["conditions"]
        changed = extended | {"conditions": [buy | {"buyable": False}, sell]}
        revised = publish(changed)
        delta = revised["changes"]
        self.assertEqual((delta["added_signals"], delta["newly_mature"], delta["no_longer_mature"],
                          delta["included"], delta["excluded"]), (0, 0, 0, 0, 1))
        removed, = delta["exclusions"]
        self.assertEqual((removed["trade_date"], removed["horizon"], removed["count"]),
                         ("2020-01-02", 2, 1))
        self.assertIn("不可成交", removed["reason"])
        self.assertNotIn("private-", json.dumps(revised))
        self.assertEqual(publish(changed), revised)
        self.assertEqual(publish(self.spec), complete)
        self.assertEqual(publish(extended)["changes"]["added_signals"], 2)
        restored = self.db.with_suffix(".restored")
        backup(self.db, restored)
        for view in (first, complete, revised):
            self.assertEqual(public_studies(restored, self.now, False, view["id"]), view)

    def test_comparison_never_pools_different_costs_or_settings_and_preserves_failures(self):
        def publish():
            key, _, _ = save_study(self.db, self.spec, self.grant, self.now)
            return public_studies(self.db, self.now, False, key)

        publish()
        self.spec["conditions"].pop()
        delta = publish()["changes"]
        self.assertEqual((delta["no_longer_mature"], delta["excluded"]), (1, 1))
        self.assertIn("缺少当日除权", delta["exclusions"][0]["reason"])
        for target, key, value in ((self.spec["costs"], "buy_bps", 4),
                                   (self.spec["evaluation"], "min_folds", 3),
                                   (self.spec, "horizons", [2])):
            target[key] = value
            result = publish()
            self.assertEqual(set(result["changes"]), {"reason"})
            self.assertTrue(result["evaluation"]["factors"][0]["failures"])
            self.assertFalse(result["evaluation"]["weights_changed"])

    def test_condition_sources_swapped_between_days_are_not_comparable(self):
        self.grant["sources"].append("unit-auxiliary")
        a, b = self.spec["conditions"]
        b["source"] = "unit-auxiliary"
        save_study(self.db, self.spec, self.grant, self.now)
        a["source"], b["source"] = b["source"], a["source"]
        current, _, _ = save_study(self.db, self.spec, self.grant, self.now)
        self.assertIn("来源", public_studies(self.db, self.now, False, current)["changes"]["reason"])

    def test_invalid_predecessor_cannot_change_an_independent_current_report(self):
        first, _, _ = save_study(self.db, self.spec, self.grant, self.now)
        self.spec["conditions"].pop()
        current, _, _ = save_study(self.db, self.spec, self.grant, self.now)
        with sqlite3.connect(self.db) as con:
            con.execute("UPDATE study_reports SET digest='invalid' WHERE id=?", (first,))
        result = public_studies(self.db, self.now, False, current)
        self.assertIn("完整性", result["changes"]["reason"])
        self.assertEqual(result["outcomes"]["counts"]["mature"], 1)
        with self.assertRaises(ValueError):
            public_studies(self.db, self.now, False, first)

    def test_frozen_input_join_reuse_event_cutoff_and_backup(self):
        before = list_runs(self.db, self.now)
        self.spec["costs"]["buy_bps"] = Decimal("3.10")
        key, created, counts = save_study(self.db, self.spec, self.grant, self.now)
        self.assertTrue(created)
        self.assertEqual((counts["simulated"], counts["mature"]), (1, 2))
        self.assertEqual(save_study(self.db, self.spec, self.grant, self.now), (key, False, counts))
        self.assertEqual(len(public_studies(self.db, self.now, False)), 1)
        self.assertFalse(public_studies(self.db, self.now, True))
        self.assertFalse(public_studies(self.db, self.now-timedelta(seconds=1), False))
        view = public_studies(self.db, self.now, False, key)
        self.assertNotIn("private-", json.dumps(view))
        self.assertEqual(view["costs"]["buy_bps"], "3.10")
        self.assertTrue(any(f["group"] != "原规则" for f in view["evaluation"]["factors"]))
        self.assertTrue(all(f["state"] == "不可判定" for f in view["evaluation"]["factors"]))
        self.assertEqual(view["outcomes"]["rows"][1]["entry_price"], "100")
        event, grant = event_fixture(before[-1])
        ingest_events(self.db, event, grant, self.now)
        other, _, revised = save_study(self.db, self.spec, self.grant, self.now)
        self.assertNotEqual(other, key)
        self.assertEqual(revised["simulated"], 0)
        report = public_studies(self.db, self.now, False, other)
        self.assertTrue(report["outcomes"]["rows"][1]["entry_interrupted"])
        self.assertEqual(view, public_studies(self.db, self.now, False, key))
        self.assertEqual(before, list_runs(self.db, self.now))
        restored = self.db.with_suffix(".restored")
        backup(self.db, restored)
        self.assertEqual(view, public_studies(restored, self.now, False, key))
        with sqlite3.connect(restored) as con:
            con.execute("UPDATE study_reports SET digest='bad'")
        with self.assertRaises(ValueError):
            backup(restored, self.db.with_suffix(".rejected"))

    def test_name_break_inside_the_window_keeps_prior_risk_and_the_failed_sample(self):
        late = "2020-01-06T15:45:00+08:00"
        for changed in (1, 2):
            with self.subTest(changed=changed):
                db = self.db.with_name(f"changed-{changed}.db")
                batches, spec, grant = study_fixture()
                for i, (data, ref, permit) in enumerate(batches):
                    stock, = data["evidence"]
                    if i == 1:
                        stock["sector_risk"]["blocked"] = True
                    if i == changed:
                        master = permit["master"]["securities"][stock["entity_id"]]
                        stock["name"] = master["name"] = "同码另一证券"
                        data["decision_at"] = ref["as_of"]
                        ref["as_of"] = data["observations"][0]["received_time"] = late
                    save(db, analyze(data, ref, self.now, permit), self.now)
                before = list_runs(db, self.now)
                key, _, counts = save_study(db, spec, grant, self.now)
                report = public_studies(db, self.now, False, key)
                label = report["outcomes"]["rows"][1]
                self.assertEqual((counts["total"], counts["eligible"], counts["simulated"]), (3, 3, 0))
                self.assertEqual((label["state"], label["execution"], label["known_at"]), ("unknown", "unknown", late))
                self.assertEqual(label["entry_price"], "100" if changed == 2 else None)
                self.assertEqual(label["invalidation_date"], "2020-01-03" if changed == 2 else None)
                self.assertIn("身份延续待核", label["reason"])
                for k in ("exit_price", "observed_pct", "gross_pct", "net_pct", "stress_pct", "close_mae_pct"):
                    self.assertIsNone(label[k])
                day = next(d for d in report["evaluation"]["daily"] if d["horizon"] == 2)
                self.assertEqual((day["eligible"], day["missing"], day["net_pct"]), (1, 1, None))
                self.assertEqual(list_runs(db, self.now), before)

    def test_missing_name_in_an_older_receipt_is_not_inferred_from_the_code(self):
        runs = list_runs(self.db, self.now)
        runs[1]["rows"][0].pop("name")
        row = evaluate_outcomes(runs, self.spec, self.now)["rows"][1]
        self.assertEqual((row["state"], row["entry_price"], row["exit_price"], row["net_pct"]),
                         ("unknown", None, None, None))
        self.assertIn("身份延续待核", row["reason"])

    def test_closure_conflict_only_inside_the_observed_holding_window(self):
        # Friday matures this one-session cohort. Monday's mark is outside it.
        self.spec["horizons"] = [1]
        self.spec["conditions"].pop()
        self.spec["calendar"]["days"]["2020-01-06"] = False
        key, _, counts = save_study(self.db, self.spec, self.grant, self.now)
        self.assertEqual(counts["mature"], 1)
        original = public_studies(self.db, self.now, False, key)
        self.spec["horizons"] = [2]
        with self.assertRaisesRegex(ValueError, "休市日与冻结交易日冲突"):
            save_study(self.db, self.spec, self.grant, self.now)
        self.assertEqual(public_studies(self.db, self.now, False, key), original)

    def test_unauthorized_data_and_future_analysis_never_write_a_report(self):
        for edit in ({"mode": "daily"}, {"sources": []}, {"through_date": "2020-01-03"},
                     {"valid_until": self.now.isoformat()}, {"local_analysis_and_archive": False}):
            with self.assertRaises(ValueError):
                save_study(self.db, self.spec, self.grant | edit, self.now)
        with self.assertRaises(ValueError):
            save_study(self.db, self.spec | {"end_date": "2020-01-07"}, self.grant, self.now)
        self.assertEqual(public_studies(self.db, self.now, False), [])

    def test_daily_correction_on_older_signal_uses_local_arrival_and_cannot_be_undone(self):
        for impact, arrival, blocked in (("risk", "14:59", True), ("unknown", "15:00", True),
                                        ("risk", "15:01", False)):
            with self.subTest(impact=impact, arrival=arrival):
                db = self.db.with_name(impact + arrival.replace(":", "") + ".db")
                batches, spec, grant = study_fixture()
                spec["mode"] = grant["mode"] = "daily"
                for i, (data, ref, permit) in enumerate([fixture(day="2019-12-31"), *batches]):
                    data["mode"] = permit["mode"] = "daily"
                    now = datetime.fromisoformat(ref["as_of"])
                    run = analyze(data, ref, now, permit)
                    save(db, run, now)
                    if i == 0:
                        batch, rights = event_fixture(run)
                        first, = batch["events"]
                        first["impact"] = "catalyst"
                        ingest_events(db, batch, rights, now + timedelta(minutes=1))
                    if i == 1:
                        correction = revision(first, "change", "correct", impact, "新证据")
                        correction["known_at"] = "2020-01-03T14:59:00+08:00"
                        ingest_events(db, batch | dict(events=[correction]), rights,
                                      datetime.fromisoformat(f"2020-01-03T{arrival}:00+08:00"))
                        release = revision(correction, "end", "resolve", "resolved", "其后解除")
                        ingest_events(db, batch | dict(events=[release]), rights,
                                      datetime.fromisoformat("2020-01-03T15:02:00+08:00"))
                key, _, _ = save_study(db, spec, grant, self.now)
                one, two, _ = public_studies(db, self.now, False, key)["outcomes"]["rows"]
                self.assertEqual((one["invalidated"], two["invalidated"]), (blocked, True))
                self.assertEqual((two["status"], two["state"], two["entry_interrupted"]),
                                 ("eligible", "mature", blocked))
                self.assertEqual((two["execution"], two["net_pct"]), ("blocked", None) if blocked
                                 else ("simulated", "4.77970252"))

    def test_prior_chains_replay_independently_and_late_release_delays_label(self):
        # An unrelated, still active official risk must not enter this stock's timeline.
        data, ref, permit = fixture(day="2019-12-27")
        stock, = data["evidence"]
        old, other = stock["entity_id"], "SZ:stock:990088"
        stock["entity_id"] = data["observations"][0]["entity_id"] = other
        data["observations"][0]["payload"]["entity_id"] = other
        for mapping in (ref["closes"], ref["reference_closes"], permit["master"]["securities"]):
            mapping[other] = mapping.pop(old)
        unrelated = analyze(data, ref, self.now, permit)
        save(self.db, unrelated, self.now)
        ingest_events(self.db, *event_fixture(unrelated), self.now)
        # Two older signals use the same local event ID for independent risks.
        for day, impact in (("2019-12-30", "unknown"), ("2019-12-31", "risk")):
            data, ref, permit = fixture(day=day)
            run = analyze(data, ref, self.now, permit)
            save(self.db, run, self.now)
            batch, rights = event_fixture(run)
            event, = batch["events"]
            event["impact"] = impact
            release = revision(event, "end", "resolve", "resolved", "原判前解除")
            if impact == "risk":
                batch["events"].append(release)
            else:
                later = batch | dict(events=[release]), rights
            ingest_events(self.db, batch, rights, self.now)
        key, _, _ = save_study(self.db, self.spec, self.grant, self.now)
        frozen = public_studies(self.db, self.now, False, key)
        row = frozen["outcomes"]["rows"][1]
        self.assertEqual((row["invalidation_date"], row["execution"]), ("2020-01-02", "blocked"))
        self.assertIn("复核", row["invalidation_reason"])
        late = self.now + timedelta(days=1)
        ingest_events(self.db, *later, late)
        revised, _, _ = save_study(self.db, self.spec, self.grant, late)
        row = public_studies(self.db, late, False, revised)["outcomes"]["rows"][1]
        self.assertEqual((row["invalidated"], row["execution"]), (False, "simulated"))
        self.assertEqual(datetime.fromisoformat(row["known_at"]), late)
        self.assertEqual(public_studies(self.db, late, False, key), frozen)

    def test_later_signal_only_interrupts_after_its_decision_and_within_its_mode(self):
        data, ref, permit = fixture("daily")
        now = datetime.fromisoformat(ref["as_of"])
        run = analyze(data, ref, now, permit)
        save(self.db, run, now)
        ingest_events(self.db, *event_fixture(run), now + timedelta(minutes=1))
        entry = next(r for r in list_runs(self.db, self.now) if r["trade_date"] == "2020-01-03")
        batch, rights = event_fixture(entry)
        event, = batch["events"]
        event.update(published_at=run["as_of"], received_time=run["as_of"], known_at=run["as_of"])
        ingest_events(self.db, batch, rights, self.now)
        key, _, _ = save_study(self.db, self.spec, self.grant, self.now)
        one, two, _ = public_studies(self.db, self.now, False, key)["outcomes"]["rows"]
        self.assertFalse(one["invalidated"])
        self.assertEqual((two["invalidation_date"], two["execution"]), ("2020-01-03", "simulated"))
        # An announcement first known after the last eligible observation
        # cannot change the frozen research inputs, even on the same chain.
        late = revision(event, "late", "resolve", "resolved", "窗口之后解除")
        late["known_at"] = "2020-01-06T15:00:01+08:00"
        ingest_events(self.db, batch | dict(events=[late]), rights, self.now)
        self.assertEqual(save_study(self.db, self.spec, self.grant, self.now)[:2], (key, False))
