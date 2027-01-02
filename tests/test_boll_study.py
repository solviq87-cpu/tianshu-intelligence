"""Synthetic end-to-end research evidence, isolated from all live archives."""
from copy import deepcopy
from datetime import date, datetime, timedelta
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
from subprocess import run
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.test_boll_williams import prices
from tests.test_ths import A, fixture as ths_fixture
from tests.test_workbench import fixture
from tianshu import ths
from tianshu.archive import save
from tianshu.boll_study import _evaluate, _observed, replay
from tianshu.boll_williams import NAMES
from tianshu.evaluation import evaluate_factors
from tianshu.outcomes import evaluate_outcomes
from tianshu.pipeline import analyze
from tools.verify_daily import CHINA


NOW = datetime(2020, 12, 1, 16, tzinfo=CHINA)


def experiment():
    days = {}
    start = date(2020, 2, 3)
    for i in range(144):
        day = start + timedelta(days=i)
        days[str(day)] = day.weekday() < 5
    dates = [d for d in days if days[d]]
    proof = dict(source="unit-local", evidence_ref="synthetic-condition")
    spec = dict(mode="synthetic", start_date=dates[60], end_date=dates[101], horizons=[2],
                calendar=dict(proof, known_at="2020-02-01T15:00:00+08:00", days=days), conditions=[],
                costs=dict(buy_bps=3, sell_bps=8, slippage_bps=5, stress_bps=15),
                evaluation=dict(baseline="eligible", train_days=10, test_days=10, min_folds=3,
                                min_samples=1, correlation_pct=95, shift_points=1))
    paths = [prices(len(dates), j) for j in range(5)]
    runs = []
    for i, d in enumerate(dates):
        t = d + "T15:08:00+08:00"
        rows = []
        for j, status in enumerate(("eligible", "eligible", "blocked", "no_match", "observe")):
            entity = "SZ:stock:99000" + str(j)
            spec["conditions"].append(dict(proof, entity_id=entity, trade_date=d, known_at=t,
                trade_status="traded", corporate_action=False, limit="none", buyable=True, sellable=True))
            p = paths[j][i]
            rows.append(dict(entity_id=entity, price=str(p), prior=str(paths[j][max(0,i-1)]),
                             name="虚构" + str(j), status=status, signal_id=f"s{i}-{j}", snapshot_id=f"p{i}-{j}",
                             source_time=d + "T15:00:00+08:00", received_time=t,
                             bar=dict(close=str(p), high=str(p+20), low=str(p-20), volume="1000"),
                             rules=[dict(name="原策略", score=51 if j == 0 else 49, threshold=50, hit=j == 0)],
                             patterns=[dict(group="研究", name="缺失", hit=None)]))
        runs.append(dict(trade_date=d, mode="synthetic", version="original-A", as_of=t, rows=rows))
    return runs, spec


class ReplayTests(TestCase):
    def test_four_independent_folds_cost_drawdown_and_overlap(self):
        runs, spec = experiment()
        original = deepcopy((runs, spec))
        baseline = evaluate_factors(runs, evaluate_outcomes(runs, spec, NOW), spec)
        result = _evaluate(runs, spec, NOW)
        self.assertEqual((runs, spec), original)
        self.assertEqual(evaluate_factors(runs, evaluate_outcomes(runs, spec, NOW), spec), baseline)
        self.assertFalse(result["promoted"] or result["weights_changed"] or result["forward_verified"])
        self.assertEqual(result["family_size"], 4)
        self.assertEqual([r["name"] for r in result["results"]], list(NAMES))
        self.assertEqual(len(result["shadow"]), 210)
        self.assertNotIn("synthetic-condition", json.dumps(result, allow_nan=False))
        for profile in result["results"]:
            self.assertEqual(profile["failures"], [])
            self.assertEqual(profile["valid_folds"], 3)
            self.assertEqual(profile["total"], 210)
            for i, fold in enumerate(profile["folds"]):
                self.assertEqual(fold["train_end"], runs[69+i*10]["trade_date"])
                self.assertEqual(fold["test_start"], runs[72+i*10]["trade_date"])
                self.assertEqual(fold["purged"], 2)
                self.assertLess(Decimal(fold["stress_pct"]), Decimal(fold["net_pct"]))
            hits = profile["hit_outcomes"]
            self.assertEqual(hits["execution"]["simulated"], hits["status"]["eligible"])
            self.assertEqual(hits["execution"]["not_selected"], hits["hit_count"]-hits["status"]["eligible"])
            self.assertGreater(hits["status"]["blocked"], 0)
            overlap, rule, missing = profile["overlap"]
            self.assertEqual(overlap["both"], hits["status"]["eligible"])
            self.assertEqual(rule["reference"], 42)
            self.assertEqual(rule["jaccard"], rule["both"]/rule["union"])
            self.assertIsNone(missing["jaccard"])
            self.assertEqual(missing["unknown"], 210)
            path = profile["paths"]
            self.assertEqual(path["grid_days"], [r["trade_date"] for r in runs[72:102:3]])
            self.assertGreater(path["invested_days"], 0)
            self.assertGreater(path["net"]["candidate"]["max_drawdown_pct"], 0)
            self.assertLess(path["stress"]["candidate"]["compounded_pct"],
                            path["net"]["candidate"]["compounded_pct"])
            self.assertIsNotNone(path["adjusted_sign_p"])
        # The baseline is paid at next close. Reversing only the fees reverses the toy result.
        spec["costs"] = dict.fromkeys(spec["costs"], 0)
        free = _evaluate(runs, spec, NOW)
        self.assertEqual(result["shadow"], free["shadow"])
        for r in free["results"]:
            self.assertGreater(r["paths"]["net"]["candidate"]["compounded_pct"], 0)
            self.assertEqual(r["paths"]["net"]["candidate"]["max_drawdown_pct"], 0)

    def test_versions_keep_their_own_hit_dates_and_all_signal_test_denominators(self):
        runs, spec = experiment()
        # Contradict MA60, flatten MA20 and create a middle-arm-only event.
        for i, p in ((17, 11000), (67, 10685), (96, 10310)):
            row = runs[i]["rows"][0]
            row["price"] = str(p)
            row["bar"].update(close=str(p), high=str(p+20), low=str(p-20))
            runs[i+1]["rows"][0]["prior"] = str(p)
        result = _evaluate(runs, spec, NOW)
        expected = [[67,77,87], [67,87], [67,77], [67,77,87,97]]
        for profile, events in zip(result["results"], expected):
            name = profile["name"]
            signals = [r["signal_id"] for r in result["shadow"]
                       if r["entity_id"].endswith("0") and r["entries"][name]]
            self.assertEqual(signals, [f"s{i}-0" for i in events])
            self.assertEqual(profile["valid_folds"], 3)
            for fold in profile["folds"]:
                self.assertEqual(fold["hit_outcomes"]["total"], 50)
                self.assertEqual(fold["test_n"], 20)
                self.assertEqual(fold["hit_outcomes"]["status"]["blocked"], 1)

    def test_gaps_do_not_reseed_from_future_archives_or_other_modes(self):
        runs, spec = experiment()
        runs[81]["verified_at"] = runs[84]["as_of"]
        dropped = runs.pop(78)
        # Copies from a different mode must not silently plug the hole.
        dropped["mode"] = "historical"
        result = _evaluate(runs + [dropped], spec, NOW)
        by_id = {r["signal_id"]: r for r in result["shadow"]}
        self.assertNotIn("s78-0", by_id)
        self.assertEqual(by_id["s79-0"]["bars"], 1)
        self.assertEqual(by_id["s82-0"]["bars"], 1)
        self.assertTrue(all(r["paths"]["net"] is None for r in result["results"]))
        self.assertTrue(any(f["day_gaps"] for r in result["results"] for f in r["folds"]))

    def test_unmatured_tail_is_not_removed(self):
        runs, spec = experiment()
        spec["end_date"] = runs[-1]["trade_date"]
        report = _evaluate(runs, spec, datetime.fromisoformat(runs[-1]["as_of"]))
        self.assertEqual(report["counts"]["pending"], 10)
        late = _evaluate(runs, spec, NOW)
        self.assertEqual(late["counts"]["unknown"], 10)
        self.assertEqual(late["counts"]["total"], report["counts"]["total"])
        self.assertEqual(report["counts"]["total"], 220)
        self.assertTrue(all(r["state"] == "不可判定" for r in report["results"]))
        self.assertTrue(all(r["paths"]["adjusted_sign_p"] is None for r in report["results"]))

    def test_prefix_timing_gaps_actions_and_exits(self):
        runs, spec = experiment()
        before = _evaluate(runs, spec, NOW)
        for r in runs[80:]:
            r["rows"][0]["bar"]["volume"] = "500000"
        later = _evaluate(runs, spec, NOW)
        self.assertEqual(before["shadow"][:100], later["shadow"][:100])
        self.assertTrue(any(1 in r["exits"] for r in before["shadow"]))
        spec["conditions"][80*5].update(corporate_action=True)
        spec["conditions"][80*5+1].update(known_at=runs[81]["as_of"])
        runs[80]["rows"][2]["prior"] = "1"
        runs[80]["rows"][3]["bar"].update(source_time=runs[80]["trade_date"]+"T14:59:00+08:00",
                                         received_time=runs[80]["as_of"])
        replayed = _evaluate(runs, spec, NOW)
        self.assertEqual([m["bars"] for m in replayed["shadow"][100:105]], [0,0,1,0,81])
        self.assertEqual([m["bars"] for m in replayed["shadow"][105:110]], [1,1,2,1,82])
        self.assertEqual(before["shadow"][:100], replayed["shadow"][:100])
        self.assertTrue(all(r["paths"]["net"] is None for r in replayed["results"]))

    def test_training_duplicate_cannot_be_relabelled_as_independent(self):
        runs, spec = experiment()
        for i, r in enumerate(runs):
            for j, row in enumerate(r["rows"]):
                row["patterns"].append(dict(group="重复研究", name="同形", hit=(i+j)%10 == 7))
        result = _evaluate(runs, spec, NOW)
        for r in result["results"]:
            self.assertIn("训练窗相关性去重", r["failures"])
            self.assertEqual(r["folds"][0]["duplicate_of"], "重复研究 · 同形")
            self.assertIsNone(r["gain_pct"])
            self.assertIsNone(r["paths"]["stress"])

    def test_blocked_labels_and_missing_costs_are_not_cash(self):
        runs, spec = experiment()
        spec["conditions"][78*5].update(trade_status="delisted")
        spec["conditions"][77*5+1].update(trade_status="suspended")
        report = _evaluate(runs, spec, NOW)
        for r in report["results"]:
            self.assertGreater(r["hit_outcomes"]["delisted"], 0)
            self.assertEqual(r["hit_outcomes"]["execution"]["blocked"], 2)
            self.assertIsNone(r["hit_outcomes"]["price_change_pct"])
            self.assertIsNone(r["paths"]["net"])
        runs, spec = experiment()
        spec["conditions"][88*5].update(limit="up")
        spec["conditions"][99*5].update(limit="down")
        for r in _evaluate(runs, spec, NOW)["results"]:
            self.assertEqual(r["hit_outcomes"]["execution"]["blocked"], 2)
            self.assertIsNone(r["paths"]["net"])
        runs, spec = experiment()
        spec["costs"].pop("stress_bps")
        for r in _evaluate(runs, spec, NOW)["results"]:
            self.assertIn("缺少明确压力成本", r["failures"])
            self.assertIsNone(r["paths"]["net"])

    def test_incomplete_days_versions_late_labels_and_duplicate_identity(self):
        runs, spec = experiment()
        spec["horizons"] = [1,2]
        for r in runs[90:]:
            r["version"] = "original-B"
        runs[71]["verified_at"] = runs[72]["as_of"]
        report = _evaluate(runs, spec, NOW)
        self.assertEqual(report["family_size"], 16)
        self.assertTrue(all(r["state"] == "不可判定" for r in report["results"]))
        self.assertTrue(any(f["late"] for r in report["results"] for f in r["folds"]))
        self.assertTrue(all(r["executable"] == 0 for r in report["results"] if r["horizon"] == 1))
        with self.assertRaises(ValueError):
            _evaluate(runs+[runs[75]], spec, NOW)
        runs[71]["rows"][0]["source_time"] = runs[71]["trade_date"]+"T14:59:59+08:00"
        with self.assertRaisesRegex(ValueError, "时点"):
            _evaluate(runs, spec, NOW)


class EntryTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.days = [r["trade_date"] for r in experiment()[0]]

    def write(self, name, content):
        path = self.root/name
        path.write_bytes(content if isinstance(content, bytes) else json.dumps(content).encode())
        path.chmod(0o600)
        return str(path)

    def cli(self, *args, reject=False):
        result = run([sys.executable, "-B", "-m", "tianshu.boll_study", *args],
                     capture_output=True, text=True, check=False)
        self.assertEqual(result.returncode, 2 if reject else 0, result.stderr)
        self.assertNotIn(str(self.root), result.stdout + result.stderr)
        if reject:
            self.assertFalse(result.stdout)
            return
        return json.loads(result.stdout)

    def test_archived_study_entry_uses_warmup_preserves_database_and_denies_expired_grant(self):
        runs, spec = experiment()
        spec["mode"] = "historical"
        db = self.root/"archive.db"
        entity = A
        spec["conditions"] = [dict(c, entity_id=entity) for c in spec["conditions"] if c["entity_id"].endswith("0")]
        for r in runs:
            data, ref, permit = fixture(day=r["trade_date"])
            stock, = data["evidence"]
            q, = data["observations"]
            p, prior = (int(r["rows"][0][k]) for k in ("price", "prior"))
            q["payload"].update(close_cny_unadjusted=p, reference_close_cny=prior)
            ref["closes"][entity], ref["reference_closes"][entity] = p, prior
            permit["sources"].extend(["unit-bars", "unit-bars-base"])
            stock.update(amount=p*1000, bar=dict(schema_version=0, entity_id=entity, source="unit-bars",
                quality="available", source_time=ref["session_close"], received_time=ref["as_of"],
                payload=dict(entity_id=entity, trade_date=r["trade_date"], batch_id=ref["batch_id"],
                             upstream="unit-bars-base", evidence_ref="synthetic-bar", known_at=ref["as_of"],
                             open=p, high=p+20, low=p-20, close=p, volume=1000, currency="CNY",
                             volume_unit="share", price_basis="unadjusted")))
            save(db, analyze(data, ref, NOW, permit), NOW)
        grant = dict(mode="historical", start_date=self.days[0], through_date=self.days[-1],
                     sources=["unit-local"], evidence_ref="synthetic-grant", valid_until=permit["valid_until"],
                     local_analysis_and_archive=True)
        db_hash = sha256(db.read_bytes()).hexdigest()
        config, rights = self.write("study.json", spec), self.write("scope.json", grant)
        args = ("shadow", config, "--grant", rights, "--db", str(db))
        result = self.cli(*args)
        self.assertEqual(result, replay(db, spec, grant, NOW))
        self.assertEqual(result["shadow"][0]["bars"], 61)
        self.assertTrue(all(result["shadow"][37]["entries"].values()))
        self.assertEqual(len(result["results"]), 4)
        refs = result["results"][0]["overlap"]
        self.assertEqual(refs[0]["name"], "eligible")
        self.assertEqual({r["name"] for r in refs if r["group"] == "原规则"}, {"趋势","动量","突破","质量","反转"})
        self.assertTrue(any(r["group"] not in ("原规则", "原判") for r in refs))
        self.assertEqual(len({(r["group"], r["name"]) for r in refs}), len(refs))
        self.assertNotIn("synthetic-grant", json.dumps(result))
        self.write("scope.json", dict(grant, valid_until=NOW.isoformat()))
        self.cli(*args, reject=True)
        self.write("scope.json", dict(grant, start_date=spec["start_date"]))
        self.cli(*args, reject=True)
        self.assertEqual(sha256(db.read_bytes()).hexdigest(), db_hash)

    def test_ths_receipt_cli_verified_and_rejects_partial_duplicate_or_changed(self):
        days = self.days[:98]
        at = datetime.fromisoformat(days[-1]+"T15:08:00+08:00")
        payload = ths_fixture("daily", [A], at, batch=True)
        group, = payload["data"]["item"]
        group["item"] = [dict(date_ms=int(datetime.fromisoformat(d+"T00:00:00+08:00").timestamp())*1000,
                              open_price=p, high_price=p+20, low_price=p-20, close_price=p,
                              volume=1000, turnover=p*1000) for d, p in zip(days, prices(len(days)))]
        url, query = ths.request("daily", [A], days[-1], start=days[0], batch=True)
        def files():
            raw = json.dumps(payload).encode()
            meta = dict(entities=[A], start=days[0], end=days[-1], raw_sha256=sha256(raw).hexdigest(),
                        url=url, query=query, http_status=200, received_at=(at+timedelta(days=1)).isoformat())
            return [self.write("receipt.json", meta), self.write("bars.json", raw)]
        pair = files()
        cfg = self.write("history.json", dict(receipts=[pair]))
        args = ("history", cfg, "--source", "ths")
        report = self.cli(*args)
        row, = report["rows"]
        self.assertEqual(row["last"]["bars"], 98)
        self.assertEqual(row["events"][-1]["day"], days[-1])
        self.assertTrue(all(row["events"][-1]["entries"].values()))
        self.assertNotIn("results", report)
        self.write("history.json", dict(receipts=[pair,pair]))
        self.cli(*args, reject=True)
        self.write("history.json", dict(receipts=[pair]))
        group["timestamp"] -= 3600000
        files()
        self.assertEqual(self.cli(*args)["missing_or_rejected"], 1)
        self.write("bars.json", {})
        self.cli(*args, reject=True)

    def test_tdx_volume_is_never_promoted_from_an_auction_page(self):
        items = [dict(trade_date=d, entity_id=A, high_cny=p+20, low_cny=p-20,
                      close_cny_unadjusted=p, volume_shares=1000) for d, p in zip(self.days, prices(98))]
        items[-2].update(close_cny_unadjusted=10310, high_cny=10330, low_cny=10290)
        x = _observed(items, "tdx", NOW)["last"]
        self.assertTrue(x["checks"]["cross_half"])
        self.assertIsNone(x["entries"][NAMES[3]])
        self.assertIsNone(x["obv_ma30"])
        with self.assertRaises(ValueError):
            _observed(items, "tdx", datetime.fromisoformat(items[-1]["trade_date"]+"T14:58:00+08:00"))
        with self.assertRaises(ValueError):
            _observed(items+[items[-1]], "tdx", NOW)

    def test_pinned_local_tdx_103_day_window_through_cli(self):
        from struct import pack
        from tests.test_ths_market import ms
        from tianshu.ths_market import ENDPOINTS

        def pinned(name, obj):
            raw = json.dumps(obj).encode()
            return [self.write(name, raw), sha256(raw).hexdigest()]

        code, index, kind = "990099.SZ", "000001.SH", "index-historical-batch"
        days = self.days[:103]
        dates = [int(d.replace("-", "")) for d in days]
        at = self.days[103]+"T09:10:00+08:00"
        raw = b"".join(pack("<5If2I", d, p, p+20, p-20, p, p*100, 10000, 0)
                       for d, p in zip(dates, prices(103)))
        (self.root/"bars").mkdir(mode=0o700)
        self.write("bars/"+code+".day", raw)
        data = dict(interval="1d", adjust=None, item=[dict(thscode=index, timestamp=ms(days[-1], "15:02:00"),
                    item=[dict(date_ms=ms(d), close_price=2500) for d in days])])
        content = pinned("index.json", dict(code=0, message="success", request_id="unit-index", data=data))
        meta = pinned("index-meta.json", dict(kind=kind, raw_sha256=content[1], received_at=at,
            http_status=200, url="https://fuyao.aicubes.cn"+ENDPOINTS[kind],
            query=dict(interval="1d", thscodes=index, start=ms(days[0]), end=ms(days[-1]))))
        px = prices(103)[-1]
        bar = dict(ErrorId="0", Date=[str(dates[-1])], Time=["0"], ForwardFactor=["1.0"],
                   Volume=["10000"], Amount=[str(px/100)], Open=[str(px/100)], Close=[str(px/100)],
                   High=[str((px+20)/100)], Low=[str((px-20)/100)])
        page = dict(ErrorId="0", has_more=False, KlinePaged=True, stock_total=1, KlineTotal={code:1},
                    Value={code:bar})
        roster = dict(ErrorId="0", Value=[dict(Code=code, Name="合成甲")])
        local = dict(days=dates, records={code:["a"*64, sha256(raw).hexdigest()]}, read_at=at)
        cfg = dict(roster=pinned("roster.json", dict(result=roster)), day=days[-1],
                   indexes=[meta, content], days=[pinned("page.json", dict(result=page))], profiles=[],
                   local_days=pinned("local.json", local))
        args = ("history", self.write("spec.json", dict(market_receipts=cfg)), "--source", "tdx")
        result = self.cli(*args)
        self.assertEqual(result["usable"], 1)
        self.assertEqual(result["rows"][0]["last"]["bars"], 103)
        self.assertIsNone(result["rows"][0]["last"]["obv"])
        self.write("bars/"+code+".day", raw[:-1])
        self.assertEqual(self.cli(*args)["missing_or_rejected"], 1)
