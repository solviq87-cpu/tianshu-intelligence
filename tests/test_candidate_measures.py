"""Synthetic point-in-time receipts and executable labels, no vendor access."""
import json
import sqlite3
from datetime import datetime
from fractions import Fraction as F
from unittest import TestCase

from tests import test_workbench
from unittest.mock import patch

from tests import test_study_measurements
from tests.test_pool_input import DAY, NOW, public_window, research_record
from tests.test_study import study_fixture
from tianshu.archive import save
from tianshu.candidate_measures import stock, _item
from tianshu.evaluation import evaluate_factors
from tianshu.outcomes import evaluate_outcomes
from tianshu.pipeline import analyze
from tianshu.pool_archive import public_pools
from tianshu.study import reproduce_study, save_study


class CandidateTests(TestCase):
    setUp = test_workbench.WorkbenchTests.setUp
    serve = test_workbench.WorkbenchTests.serve
    request = test_workbench.WorkbenchTests.request

    def test_frozen_pool_and_learning_endpoints(self):
        for i, (data, ref, permit) in enumerate(public_window()):
            extra, clock, _ = research_record(data["market"]["trade_date"])
            permit["sources"].append("eastmoney")
            ref["as_of"] = data["market"]["known_at"] = data["evidence"][0]["known_at"] = clock["as_of"]
            for name in ("context", "rotation"):
                data["market"][name] = extra["market"][name]
            data["market"]["context"]["payload"]["indexes"][0].update(prior=2999+i, close=3000+i)
            run = analyze(data, ref, NOW, permit, db=self.db)
            save(self.db, run, NOW)
        row, = run["rows"]
        _, spec, grant = study_fixture()
        spec.update(start_date=DAY, end_date=DAY, horizons=[1], conditions=[])
        spec["calendar"].update(known_at=ref["as_of"], days={DAY: True})
        grant.update(start_date=DAY, through_date=DAY, valid_until=permit["valid_until"])
        key, _, _ = save_study(self.db, spec, grant, NOW)
        self.assertEqual(key, save_study(self.db, spec, grant, NOW)[0])
        with sqlite3.connect(self.db) as con:
            frozen, at = con.execute("SELECT frozen,recorded_at FROM study_reports").fetchone()
            report = json.loads(frozen)
            reproduce_study(con, report, at)
            regimes = report.pop("regimes")
            reproduce_study(con, report, at)  # Legacy reports remain readable.
            report["regimes"] = []
            with self.assertRaises(ValueError):
                reproduce_study(con, report, at)
            report["regimes"] = regimes
            report["candidates"].clear()
            with self.assertRaises(ValueError):
                reproduce_study(con, report, at)
        with self.serve(self.db) as port:
            pool = json.loads(self.request(port, "/api/pools?signal={signal_id}&snapshot={snapshot_id}".format(**row)))
            report = json.loads(self.request(port, "/api/studies?report="+key))
        self.assertEqual(len(pool["pools"]), 22)
        group, = [g for g in report["regimes"][0]["groups"] if g["total"]]
        self.assertEqual(group["name"], run["regime"]["regime"] or "缺证")
        self.assertEqual(group["total"], 1)
        values = pool["rows"][0]["candidate_values"]
        self.assertEqual((len(values), len(pool["candidate_market"])), (8, 5))
        all_items = values + pool["candidate_market"]
        self.assertTrue(all(x["value"] is not None for x in all_items), all_items)
        v = {x["key"]: float(x["value"]) for x in all_items}
        self.assertAlmostEqual(v["trend"], 1.4)
        self.assertAlmostEqual(v["relative"], 1.4-2/3)
        self.assertAlmostEqual(v["flow"], 10000/data["evidence"][0]["amount"])
        self.assertAlmostEqual(v["activity"], data["evidence"][0]["amount"]/1e8)
        self.assertEqual(v["drawdown"], 0)
        self.assertEqual(len(report["candidates"][0]["daily"][0]["coverage"]), 8)
        self.assertTrue(report["candidates"][0]["failures"])
        self.assertFalse(report["evaluation"]["promoted"])

    def test_pool_memberships_unchanged_without_candidates(self):
        data, ref, permit = research_record(DAY)
        run = analyze(data, ref, NOW, permit, db=self.db)
        row, = run["rows"]
        other = self.db.with_name("control.sqlite")
        with patch("tianshu.candidate_measures.stock", return_value=[]), \
                patch("tianshu.candidate_measures.finish", return_value=[]):
            save(other, run, NOW)
        save(self.db, run, NOW)
        control, current = [public_pools(path, NOW, False, row["signal_id"], row["snapshot_id"])
                            for path in (other, self.db)]
        self.assertEqual(control["pools"], current["pools"])
        self.assertEqual(control["rows"][0]["patterns"], current["rows"][0]["patterns"])
        self.assertTrue(all(v["value"] is None for v in current["rows"][0]["candidate_values"]
                            if v["key"] != "flow"))

    def test_missing_adjustment_flat_price_and_extreme(self):
        bars = [dict(close=F(1), prior=F(1), high=F(1), low=F(1), volume=1, action="none") for _ in range(21)]
        items = {m["key"]: m["value"] for m in stock(bars, {}, {}, set())}
        self.assertEqual(items["risk"], "0")
        for k in ("loss", "position", "flow"):
            self.assertIsNone(items[k])
        for field, value in (("action", "split"), ("volume", 0), ("prior", F(2))):
            changed = list(bars)
            changed[10] = dict(bars[10], **{field: value})
            self.assertTrue(all(m["value"] is None for m in stock(changed, {}, {}, set())))
        fund = stock([], {}, {"amount": 100}, set(), (("tdx",), -10))[3]
        self.assertEqual(fund["value"], "-10")
        self.assertTrue(fund["version"].endswith("tdx"))
        self.assertIsNone(_item("x", "极端", F(10**300), "")["value"])

    def test_same_batch_forward_and_formal_isolation(self):
        with patch.object(test_study_measurements, "evaluate_factors") as evaluator:
            test_study_measurements.rolling_study("complete")
        runs, outcomes, spec = evaluator.call_args.args
        formal = evaluate_factors(runs, outcomes, spec)
        for i, run in enumerate(runs):
            for j, r in enumerate(run["rows"]):
                r["_candidate"] = dict(batch=i, basis="test", values=[_item("trend", "趋势", j, "")],
                                       market=[_item("index", "指数", i, "")])

        def check():
            candidates = []
            self.assertEqual(evaluate_factors(runs, outcomes, spec, candidate_report=candidates), formal)
            return candidates[0]

        result = check()
        self.assertEqual(result["sampled_days"], 3)
        self.assertEqual(len(result["market"]), 1)
        self.assertEqual(float(result["market"][0]["net"]), -1)
        self.assertEqual(float(result["measures"][0]["net"]["mean"]), -1)
        self.assertEqual(result["daily"][0]["coverage"][0]["executable"], 2)
        spec["horizons"].append(1)
        failed = []
        evaluate_factors(runs, evaluate_outcomes(runs, spec, datetime.fromisoformat("2020-01-16T17:00:00+08:00")),
                         spec, candidate_report=failed)
        self.assertTrue(failed[0]["failures"])
        self.assertFalse(failed[0]["market"])
        spec["horizons"].pop()
        pack = runs[4]["rows"][0]["_candidate"]
        pack["values"][0]["value"] = None
        self.assertIsNone(check()["measures"][0]["net"])
        pack["batch"] = "other"
        self.assertFalse(check()["market"])
