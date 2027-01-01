"""Post-close integration using only fictional decisions and a disposable reader."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timedelta
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from tests.test_study import study_fixture
from tests.test_collection import endpoint, inputs, feeds
from tianshu.scheduler import run
from tianshu.archive import list_runs
from tianshu.auto_close import auto_close
from tianshu.auto_study import collect_study
from tianshu.evaluation import evaluate_factors
from tianshu.outbox import public_outbox
from tianshu.study import public_studies


class Journal:
    def __init__(self, permit, spec, grant, close):
        self.now = close + timedelta(seconds=1)
        self.day = permit["trade_date"]
        self.state = {"receipts": {k: {"at": close.isoformat()} for k in ("context", "daily", "reference")}}
        self.requests = 0
        self.first = None
        route = dict(source="unit-local", upstream="unit-conditions")
        grant.update(mode="daily", sources=list(route.values()))
        study = {k: spec[k] for k in ("start_date", "horizons", "costs", "evaluation")}
        self.plan = dict(routes={"study": route}, sources=permit["sources"] + ["unit-conditions"],
                         study=dict(study, grant=grant), batch_id=permit["batch_id"], evidence_ref=permit["evidence_ref"])
        self.response = dict(route, trade_date=self.day, batch_id=permit["batch_id"],
                             calendar=spec["calendar"], conditions=spec["conditions"])

    def checked_time(self):
        return self.now

    def once(self, kind, verify):
        if kind != "study":
            raise AssertionError("不得再次采集行情")
        if self.first is None:
            self.requests += 1
            result = verify(self.response, self.now)
            self.first = deepcopy(self.response), self.now
            return result
        return verify(*self.first)


class ScheduledStudyTests(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "daily.sqlite"
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("须离线")))
        batches, spec, grant = study_fixture()
        for snapshot, reference, permit in batches:
            snapshot["mode"] = permit["mode"] = "daily"
            close = datetime.fromisoformat(reference["as_of"])
            responses = {"daily": snapshot, "reference": reference}
            auto_close(self.db, permit, responses.__getitem__, clock=lambda: close)
        self.reader = Journal(permit, spec, grant, close)

    def test_daily_maturity_reuses_originals_and_never_promotes(self):
        r = self.reader
        before = list_runs(self.db, r.now)
        notices = public_outbox(self.db, r.now, False)
        result = collect_study(r, self.db, None)
        self.assertEqual(result, dict(state="new", total=9, mature=3, simulated=1))
        r.now += timedelta(seconds=10)
        self.assertEqual(collect_study(r, self.db, 0), result | {"state": "complete"})
        self.assertEqual(r.requests, 1)
        item, = public_studies(self.db, r.now, False)
        view = public_studies(self.db, r.now, False, item["id"])
        self.assertEqual(view["outcomes"]["counts"]["pending"], 6)
        self.assertEqual(len(view["regimes"]), 3)
        groups = [group for period in view["regimes"] for group in period["groups"]]
        self.assertEqual(sum(g["pending"] for g in groups), 6)
        self.assertEqual(sum(g["total"] for g in groups), 9)
        self.assertTrue(all(f["gain"] is None for g in groups for f in g["factors"]))
        self.assertEqual(view["end_date"], r.day)
        self.assertFalse(view["evaluation"]["promoted"] or view["evaluation"]["weights_changed"])
        self.assertEqual(list_runs(self.db, r.now), before)
        self.assertEqual(public_outbox(self.db, r.now, False), notices)

    def test_observation_feed_cannot_confirm_trading_days_or_execution_via_a_wrapper(self):
        reader = self.reader
        feed = "api.tickflow.org"
        reader.plan["sources"].append(feed)
        reader.plan["study"]["grant"]["sources"].append(feed)
        before = list_runs(self.db, reader.now)
        for part in (reader.response["calendar"], reader.response["conditions"][0]):
            with patch.dict(part, source=feed), self.assertRaisesRegex(ValueError, "仅供观察"):
                collect_study(reader, self.db, None)
            self.assertIsNone(reader.first)
            self.assertFalse(public_studies(self.db, reader.now, False))
        self.assertEqual(collect_study(reader, self.db, None)["simulated"], 1)
        self.assertEqual(before, list_runs(self.db, reader.now))

    def test_earlier_pools_cannot_substitute_for_the_current_close(self):
        r = self.reader
        with closing(sqlite3.connect(self.db)) as con, con:
            con.execute("DELETE FROM pool_batches WHERE run_id IN "
                        "(SELECT id FROM runs WHERE trade_date=? AND batch_id=?)", (r.day, r.plan["batch_id"]))
            self.assertEqual(con.execute("SELECT count(*) FROM pool_batches").fetchone(), (2,))
        with self.assertRaisesRegex(ValueError, "选股池"):
            collect_study(r, self.db, None)
        self.assertEqual(r.requests, 0)
        self.assertEqual(public_studies(self.db, r.now, False), [])

    def test_invalid_grant_or_mismatched_close_stops_before_collection(self):
        r = self.reader
        opts = r.plan["study"]
        for change in ({"mode": "historical"}, {"through_date": "2020-01-03"},
                       {"sources": ["unit-local"]}, {"local_analysis_and_archive": False},
                       {"valid_until": r.now.isoformat()}):
            with self.subTest(change=change), patch.dict(opts["grant"], change), self.assertRaises(ValueError):
                collect_study(r, self.db, None)
        r.state["receipts"]["reference"]["at"] = r.now.isoformat()
        with self.assertRaises(ValueError):
            collect_study(r, self.db, None)
        self.assertEqual(r.requests, 0)

    def test_provider_cannot_choose_costs_or_send_future_or_unlicensed_conditions(self):
        r = self.reader
        first = r.response["conditions"][0]
        for change in ({"costs": {}}, {"batch_id": "other"}, {"upstream": "unit-other"},
                       {"conditions": [dict(first, source="unit-other")]},
                       {"conditions": [dict(first, known_at=(r.now+timedelta(seconds=1)).isoformat())]}):
            with self.subTest(change=list(change)), patch.dict(r.response, change), self.assertRaises(ValueError):
                collect_study(r, self.db, None)
        self.assertIsNone(r.first)
        self.assertEqual(public_studies(self.db, r.now, False), [])
        r.response["conditions"] = []
        result = collect_study(r, self.db, None)
        self.assertEqual(result, dict(state="new", total=9, mature=0, simulated=0))

    def test_false_holiday_cannot_move_fridays_label_to_monday_or_poison_retry(self):
        r = self.reader
        corrected = deepcopy(r.response)
        r.response["calendar"]["days"]["2020-01-03"] = False
        del r.response["conditions"][0]
        with self.assertRaisesRegex(ValueError, "休市日与冻结交易日冲突"):
            collect_study(r, self.db, None)
        self.assertIsNone(r.first)
        self.assertEqual(public_studies(self.db, r.now, False), [])

        r.response = corrected
        self.assertEqual(collect_study(r, self.db, None)["total"], 9)
        item, = public_studies(self.db, r.now, False)
        first = public_studies(self.db, r.now, False, item["id"])["outcomes"]["rows"][0]
        self.assertEqual((first["exit_date"], first["gross_pct"]), ("2020-01-03", "0.00000000"))

    def test_expiry_during_evaluation_rolls_back_report_only(self):
        r = self.reader
        until = r.now + timedelta(seconds=1)
        r.plan["study"]["grant"]["valid_until"] = until.isoformat()

        def evaluate(*args):
            result = evaluate_factors(*args)
            r.now = until
            return result

        with patch("tianshu.study.evaluate_factors", side_effect=evaluate), self.assertRaisesRegex(ValueError, "失效"):
            collect_study(r, self.db, None)
        self.assertEqual(public_studies(self.db, r.now, False), [])
        self.assertEqual(len(list_runs(self.db, r.now)), 3)

class BackgroundStudyTests(TestCase):
    def test_three_days_from_http_freeze_study_and_keep_daily_when_study_missing(self):
        batches, spec, grant = study_fixture()
        data, calls = {}, []
        url = self.enterContext(feeds(data, calls))
        db = Path(self.enterContext(TemporaryDirectory())) / "work.sqlite"
        plan, _, _ = inputs(url)
        route = endpoint(url+"study", "unit-local", "unit-conditions")
        plan["routes"]["study"] = route
        plan["sources"].append(route["upstream"])
        plan["study"] = {k: spec[k] for k in ("start_date", "horizons", "costs", "evaluation")}
        grant.update(mode="daily", sources=[route["source"], route["upstream"]])
        plan["study"]["grant"] = grant
        plan.update(valid_from="2020-01-02T00:00:00+08:00", valid_until="2020-01-07T00:00:00+08:00")
        for snap, ref, permit in batches:
            now = datetime.fromisoformat(ref["as_of"])
            day = permit["trade_date"]
            calendar = dict(spec["calendar"], days={d:v for d,v in spec["calendar"]["days"].items() if d <= day})
            data.update(context=dict(calendar=permit["calendar"], master=permit["master"]),
                        daily=dict(snapshot=dict(snap, mode="daily"), quote_origin=ref["quote_origin"]),
                        reference={k:v for k,v in ref.items() if k not in ("source", "quote_origin", "batch_id")},
                        study=dict(trade_date=day, batch_id=plan["batch_id"], calendar=calendar,
                                   source=route["source"], upstream=route["upstream"],
                                   conditions=[x for x in spec["conditions"] if x["trade_date"] <= day]))
            if day == spec["start_date"]:
                answer, data["study"] = data["study"], 429
                result = run(db, plan, once=True, clock=lambda: now)
                self.assertEqual((result["close"]["state"], result["study"]["state"]), ("new", "rate_limit"))
                data["study"] = answer
                now += timedelta(seconds=4)
            result = run(db, plan, once=True, clock=lambda: now)
            self.assertEqual(result["study"]["state"], "new", result)
        self.assertEqual(result["study"]["mature"], 3)
        self.assertEqual(result["study"]["total"], 9)
        self.assertEqual(run(db, plan, once=True, clock=lambda: now)["study"]["state"], "complete")
        self.assertEqual(len(public_studies(db, now, False)), 3)
        self.assertEqual([k for k,q in calls].count("daily"), 3)
        self.assertEqual([k for k,q in calls].count("study"), 4)
