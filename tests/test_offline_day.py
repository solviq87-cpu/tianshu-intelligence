"""Disposable fictional receipts through run, the paired workbench and the same review."""
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
from unittest import TestCase
from unittest.mock import patch

from tests import test_workbench as workbench
from tests.test_baostock import BASE, table
from tianshu import __main__ as app
from tianshu.review import public_reviews
from tianshu.web import public_runs


def batch(*, csv=False):
    data, ref, permit = workbench.exchange_fixture("SSE")
    del data["observations"]
    ev, = data["evidence"]
    key = ev["entity_id"]
    day = ev["trade_date"]
    source, upstream = ("BaoStock", "BaoStock") if csv else ("tdx-tq", "tdx")
    permit["sources"].extend(sorted({source, upstream}))
    ref["source"] = source
    ref["quote_origin"]["upstream"] = upstream
    receipt = dict(format="baostock-day" if csv else "tdx-tq-day", received_time=day+"T15:32:00+08:00")
    proof = dict(entity_id=key, trade_date=day, batch_id=ref["batch_id"], upstream=upstream,
                 evidence_ref="private-test-publication", trading_scope="full_day")
    if csv:
        raw = table(dict(BASE, date=day, code="sh.609999", volume="500000", amount="5000000",
                         close="11", high="11", turn="2"))
    else:
        # Two in the original request, only one in the independent point-in-time scope.
        codes = ["609999.SH", "609998.SH"]
        receipt.update(version="1.3.6", request=dict(id=8, method="get_market_data",
            params=dict(period="1d", count=1, end_time=day.replace("-", ""),
                        dividend_type="none", fill_data=False, stock_list=codes)))
        item = dict(Date=[day.replace("-", "")], Time=["0"], ErrorId="0", ForwardFactor=["1.0"],
                    Open=["10.00"], High=["11.00"], Low=["9.80"], Close=["11.00"],
                    Volume=["500000"], Amount=["500.00"])
        raw = json.dumps(dict(id=8, result=dict(ErrorId="0", has_more=False, KlinePaged=True,
            stock_total=2, KlineTotal=dict.fromkeys(codes, 1), Value=dict.fromkeys(codes, item)))).encode()
        ev.update(amount_unit="CNY", turnover_pct=2,
                  amount_parts=dict(auction_cny=5000000, after_hours_cny=1100, total_wan_cny=500.11))
        proof.update(version="1.3.6", price_basis="unadjusted", bar_scope="auction",
                     reference_close_cny=10, volume_shares=500100, after_hours_shares=100,
                     auction_amount_basis="exact_wan")
    proof["raw_sha256"] = sha256(raw).hexdigest()
    pub = dict(schema_version=0, entity_id=key, source=source, quality="available",
               source_time=day+"T15:30:00+08:00", received_time=day+"T15:34:00+08:00", payload=proof)
    return dict(snapshot=data, publications={key: pub}, receipt=receipt), ref, permit, raw


class OfflineDayTests(TestCase):
    def setUp(self):
        self.work = workbench.WorkbenchTests("runTest")
        self.work.setUp()
        self.addCleanup(self.work.doCleanups)
        self.db = self.work.db

    def files(self, inputs, ref, permit, raw):
        paths = []
        for name, value in zip(("inputs", "ref", "permit", "raw"), (inputs, ref, permit, raw)):
            path = self.work.directory / name
            path.touch(mode=0o600)
            path.write_bytes(value if isinstance(value, bytes) else json.dumps(value).encode())
            paths.append(path)
        return paths

    def test_run_to_private_workbench_pools_and_review(self):
        inputs, ref, permit, raw = batch()
        *args, path = self.files(inputs, ref, permit, raw)
        for _ in range(2):
            self.work.cli("run", *args, "--day-file", path, "--db", self.db)
        # A revised proof must not replace an already frozen decision.
        next(iter(inputs["publications"].values()))["payload"]["evidence_ref"] = "changed-proof"
        self.files(inputs, ref, permit, raw)
        self.work.cli("run", *args, "--day-file", path, "--db", self.db, expected=1)
        self.assertEqual(path.read_bytes(), raw)
        with self.work.serve(self.db) as port:
            self.work.request(port, "/api/reviews", expected=401, Cookie="")
            run, = json.loads(self.work.request(port))
            row, = run["rows"]
            view = json.loads(self.work.request(port,
                "/api/pools?signal=" + row["signal_id"] + "&snapshot=" + row["snapshot_id"]))
            review, = json.loads(self.work.request(port, "/api/reviews"))
        self.assertEqual((run["mode"], row["status"], row["notification"]), ("historical", "eligible", "不发送"))
        self.assertEqual((row["bar"]["volume"], row["price"], row["source_time"]),
                         ("500100", "11.00", "2026-07-07T15:30:00+08:00"))
        self.assertEqual(Decimal(row["amount"]), 5_001_100)
        self.assertEqual((len(view["pools"]), len(view["rows"])), (22, 1))
        self.assertEqual(review["batch_id"], run["batch_id"])
        self.assertEqual(review["rows"][0]["signal_id"], row["signal_id"])
        self.assertEqual(review["rows"][0]["risk"], row["risk"])
        shown = json.dumps([view, run, review])
        for text in ("private-test-publication", sha256(raw).hexdigest(), "609998"):
            self.assertNotIn(text, shown)

    def test_daily_risk_block_and_csv_missing_factor(self):
        for expected in ("eligible", "blocked", "observe"):
            bundle, ref, permit, raw = batch(csv=expected == "observe")
            data = bundle["snapshot"]
            data["mode"] = permit["mode"] = "daily"
            if expected == "observe":
                data["evidence"][0]["factors"].pop("riskScore")
            elif expected == "blocked":
                data["market"]["risk"].update(blocked=True, reason="合成风险拦截")
            *args, path = self.files(bundle, ref, permit, raw)
            instant = datetime.fromisoformat(ref["as_of"])
            db = self.db.with_name(expected + ".sqlite")
            with patch.object(app, "datetime") as clock:
                clock.now.return_value = instant
                app.ingest(db, *args, day_file=path)
            run, = public_runs(db, instant, False)
            row, = run["rows"]
            self.assertEqual((run["mode"], row["status"]), ("daily", expected))
            report, = public_reviews(db, instant, False)
            if expected != "eligible":
                self.assertFalse(report["rows"][0]["candidate"])
            self.assertEqual(report["rows"][0]["signal_id"], row["signal_id"])

    def test_incomplete_or_conflicting_evidence_never_enters_archive(self):
        inputs, ref, permit, raw = batch()
        pub, = inputs["publications"].values()
        receipt, ev, proof = inputs["receipt"], inputs["snapshot"]["evidence"][0], pub["payload"]
        req = receipt["request"]
        page = json.loads(raw)
        page["result"]["Value"]["609998.SH"]["Close"] = ["0"]
        bad = json.dumps(page).encode()
        for issue, target, change, original in (
            ("missing parts", ev, dict(amount_parts={}), raw),
            ("missing time", pub, dict(source_time=None), raw),
            ("late master", permit["master"], dict(known_at="2026-07-07T15:36:00+08:00"), raw),
            ("wrong day", req["params"], dict(end_time="20260706"), raw),
            ("same roster", permit["master"], dict(source="tdx"), raw),
            ("permission", permit, dict(local_analysis_and_archive=False), raw),
            ("same upstream", ref["benchmark"], dict(upstream="tdx"), raw),
            ("same proof", ref["benchmark"], dict(evidence_ref=proof["evidence_ref"]), raw),
            ("prior", proof, dict(reference_close_cny=9), raw),
            ("digest", proof, {}, raw + b" "),
            ("version", receipt, dict(version="1.3.7"), raw),
            ("partial", req["params"], dict(stock_list=req["params"]["stock_list"]+["609997.SH"]), raw),
            ("adjusted", req["params"], dict(dividend_type="front"), raw),
            ("missing publication", inputs, dict(publications={}), raw),
            ("wrong request", req, dict(id=9), raw),
            ("auction only", proof, dict(volume_shares=500000), raw),
            ("late", receipt, dict(received_time="2026-07-07T15:36:00+08:00"), raw),
            ("bad unselected row", proof, dict(raw_sha256=sha256(bad).hexdigest()), bad),
        ):
            with self.subTest(issue=issue), patch.dict(target, change):
                *args, path = self.files(inputs, ref, permit, original)
                with self.assertRaises(ValueError):
                    app.ingest(self.db, *args, day_file=path)
                self.assertFalse(self.db.exists())
