import json
import unittest
from copy import deepcopy
from datetime import datetime, timedelta
from decimal import Decimal, localcontext
from pathlib import Path

from tianshu.pipeline import analyze
from tools.verify_daily import _load


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.data = _load(EXAMPLES / "synthetic.json")
        self.ref = _load(EXAMPLES / "reference.json")
        self.now = datetime.fromisoformat(self.ref["as_of"])

    def rows(self, data):
        run = analyze(data, self.ref, self.now)
        return {row["entity_id"]: row for row in run["rows"]}

    def test_out_of_order_quotes_keep_identity_and_explain_results(self):
        rows = self.rows(self.data)
        self.data["observations"].reverse()
        self.assertEqual(self.rows(self.data), rows)
        self.assertIn("31.01", rows["SZ:stock:990005"]["reasons"][0])
        self.assertEqual({k: row["status"] for k, row in rows.items()}, {
            "SH:stock:990001": "eligible", "SH:stock:990002": "eligible",
            "SH:stock:990003": "blocked", "SZ:stock:990004": "observe",
            "SZ:stock:990005": "no_match", "SZ:stock:990006": "no_match",
        })
        for entity, row in rows.items():
            self.assertEqual(row["price"], str(self.ref["closes"][entity]))
            self.assertEqual(row["prior"], str(self.ref["reference_closes"][entity]))
            self.assertTrue(row["reasons"])
        self.assertEqual(len({r["signal_id"] for r in rows.values()}), len(rows))
        blocked = rows["SH:stock:990003"]
        self.assertTrue(all(rule["hit"] for rule in blocked["rules"]))
        self.assertIn("公告", "".join(blocked["reasons"]))
        weak = rows["SZ:stock:990005"]
        self.assertEqual([r["name"] for r in weak["rules"] if r["hit"]], ["动量"])
        self.assertEqual(rows["SZ:stock:990006"]["pct"], "-2.12")

    def test_complete_batch_with_no_hits_is_not_missing_data(self):
        for ev in self.data["evidence"]:
            ev["factors"] = dict.fromkeys(ev["factors"], 0) | {
                "momentumScore": 0, "closeStrengthScore": 0, "turnoverQualityScore": 0,
            }
            ev["turnover_pct"] = 0
            ev["announcements"]["items"] = []
        rows = self.rows(self.data)
        self.assertEqual(len(rows), len(self.ref["closes"]))
        for row in rows.values():
            self.assertEqual(row["status"], "no_match")
            self.assertEqual(len(row["rules"]), 5)
            self.assertFalse(any(rule["hit"] for rule in row["rules"]))

    def test_gaps_explain_why_raw_hits_cannot_decide_the_batch(self):
        market = self.data["market"]["scores"]
        del market["breadthScore"]
        market.update(sentimentScore=False, riskScore=0)
        self.data["evidence"][0]["factors"].update(oversoldScore=80, reversalScore=80)
        stock = self.data["evidence"][1]
        del stock["factors"]["maAlignmentScore"], stock["factors"]["liquidityScore"]
        rows = self.rows(self.data)
        first = rows["SH:stock:990001"]
        self.assertEqual((first["status"], sum(s["hit"] for s in first["rules"])), ("observe", 5))
        self.assertIn("市场分项缺失或无效（市场宽度、市场情绪）", first["reasons"])
        partial = rows[stock["entity_id"]]
        self.assertIn("趋势因子缺失或无效（均线结构）", partial["reasons"])
        self.assertNotIn("流动性", "".join(partial["reasons"]))  # derived from verified amount
        blocked = rows["SH:stock:990003"]
        self.assertEqual((blocked["status"], blocked["reasons"][0]), ("blocked", "公告硬风险"))
        self.assertIn("市场宽度", "".join(blocked["reasons"]))

    def test_archive_preserves_decimal_types_and_snapshot_identity(self):
        run = analyze(self.data, self.ref, self.now)
        ref, data = json.loads(run["frozen_inputs"], parse_float=Decimal)
        self.assertEqual((ref, data), (self.ref, self.data))
        self.assertEqual(analyze(data, ref, self.now)["rows"], run["rows"])
        ev = data["evidence"][0]
        ev["turnover_pct"] = str(ev["turnover_pct"])
        changed = self.rows(data)[ev["entity_id"]]
        original = self.rows(self.data)[ev["entity_id"]]
        self.assertEqual((original["status"], changed["status"]), ("eligible", "observe"))
        self.assertNotEqual(original["snapshot_id"], changed["snapshot_id"])

    def test_return_must_not_round_up_into_a_momentum_hit(self):
        # A one-yuan gain here is just below 1 2/3%, even though it displays as 1.67%.
        ev = self.data["evidence"][4]
        entity = ev["entity_id"]
        ev["factors"].update(trendScore=60, maAlignmentScore=55)
        quote = self.data["observations"][4]["payload"]
        self.ref["closes"][entity] = quote["close_cny_unadjusted"] = Decimal("61.01")
        self.ref["reference_closes"][entity] = quote["reference_close_cny"] = Decimal("60.01")
        original = self.rows(self.data)[entity]
        self.assertEqual(original["status"], "no_match")
        with localcontext() as context:
            context.prec = 3
            self.assertEqual(self.rows(self.data)[entity], original)

    def test_missing_turnover_preserves_only_a_proven_momentum_hit(self):
        # The original +2% case earns 30 + 20 before any turnover points.
        stock = self.data["evidence"][0]
        entity = stock["entity_id"]
        quote = self.data["observations"][0]["payload"]
        del stock["turnover_pct"]
        for prior, close, proven in ((100, 102, True), (60, 61, True),
                                     (Decimal("60.01"), Decimal("61.01"), False)):
            with self.subTest(prior=prior):
                self.ref["reference_closes"][entity] = quote["reference_close_cny"] = prior
                self.ref["closes"][entity] = quote["close_cny_unadjusted"] = close
                row = self.rows(self.data)[entity]
                self.assertEqual(row["status"], "observe")
                self.assertIsNone(row["turnover"])
                self.assertNotIn("动量", [r["name"] for r in row["rules"]])
                self.assertEqual("动量独立命中" in "".join(row["reasons"]), proven)
                if proven:
                    reason = next(r for r in row["reasons"] if "动量独立命中" in r)
                    for label in ("已核 50 分", "动量强度", "收盘强度", "换手质量缺证", "不计入组合"):
                        self.assertIn(label, reason)

        self.ref["closes"][entity] = quote["close_cny_unadjusted"] = 62
        stock["factors"] = {"riskScore": 85}
        row = self.rows(self.data)[entity]
        self.assertEqual((row["status"], row["rules"]), ("blocked", []))
        self.assertIn("动量独立命中", "".join(row["reasons"]))
        for key, value in (("momentumScore", 0), ("closeStrengthScore", False),
                           ("turnoverQualityScore", None)):
            stock["factors"] = {key: value}
            self.assertNotIn("动量独立命中", "".join(self.rows(self.data)[entity]["reasons"]))

    def test_conflicting_or_future_evidence_rejects_whole_batch(self):
        late = (self.now + timedelta(seconds=1)).isoformat()
        for path, patch in [
            (("evidence", 0), {"batch_id": "other"}),
            (("evidence", 0), {"entity_id": self.data["evidence"][1]["entity_id"]}),
            (("evidence", 0), {"known_at": self.ref["session_close"]}),
            (("market",), {"trade_date": "2020-01-01"}),
            (("market",), {"known_at": late}),
            (("market", "risk"), {"trade_date": "2019-12-31"}),
            (("evidence", 0, "announcements"), {"blocked": True}),
            (("evidence", 0, "sector_risk"), {"entity_id": "SH:stock:990003"}),
            (("evidence", 0, "factors"), {"风险评分": 95}),
            (("evidence", 0), {"suspended": True}),
            (("observations", 1), {"quality": "stale"}),
            (("observations", 0, "payload"), {"reference_close_cny": 1}),
            (("evidence", 2, "announcements", "items", 0), {"known_at": late}),
            (("evidence", 2, "announcements", "items", 0), {"entity_id": "SZ:stock:990003"}),
        ]:
            with self.subTest(path=path, patch=patch):
                data = deepcopy(self.data)
                record = data
                for key in path:
                    record = record[key]
                record.update(patch)
                with self.assertRaises(ValueError):
                    self.rows(data)

    def test_missing_proof_and_known_blocks_take_precedence(self):
        for field in ("announcements", "sector_risk", "turnover_pct", "is_st", "factors"):
            with self.subTest(field=field):
                data = deepcopy(self.data)
                ev = data["evidence"][0]
                del ev[field]
                self.assertEqual(self.rows(data)[ev["entity_id"]]["status"], "observe")
                ev["tradable"] = False
                self.assertEqual(self.rows(data)[ev["entity_id"]]["status"], "blocked")
        del self.data["market"]["scores"]["riskScore"]
        rows = self.rows(self.data)
        self.assertEqual(rows["SH:stock:990001"]["status"], "observe")
        self.assertEqual(rows["SH:stock:990003"]["status"], "blocked")

    def permit_fixture(self, mode):
        # Isolated stand-ins exercise the scope checks without any real grant or I/O.
        self.data.update(mode=mode, calendar_source="unit-calendar", master_source="unit-master")
        self.ref["source"] = "unit-quotes"
        self.ref["quote_origin"] = dict(upstream="unit-quotes", evidence_ref="unit-price-packet")
        self.ref["benchmark"] = dict(
            source="unit-prices", upstream="unit-prices", trade_date="2020-01-02",
            source_time=self.ref["session_close"], received_time=self.ref["as_of"],
            known_at=self.ref["as_of"], evidence_ref="unit-price-report", batch_id="unit-price-check",
        )
        self.data["market"]["source"] = "unit-market"
        for item in self.data["observations"]:
            item["source"] = "unit-quotes"
        for item in self.data["evidence"]:
            item["source"] = "unit-factors"
            item["announcements"]["source"] = "unit-disclosures"
        return dict(
            mode=mode, batch_id=self.ref["batch_id"], trade_date="2020-01-02",
            sources=["unit-calendar", "unit-master", "unit-quotes", "unit-market", "unit-prices",
                     "unit-factors", "unit-disclosures"],
            local_analysis_and_archive=True, evidence_ref="unit-test",
            calendar=dict(source="unit-calendar", trade_date="2020-01-02",
                          known_at=self.ref["session_close"], is_open=True,
                          session_close=self.ref["session_close"]),
            master=dict(source="unit-master", trade_date="2020-01-02",
                        known_at=self.ref["session_close"],
                        securities={r["entity_id"]: dict(name=r["name"], sector=r["sector"],
                                    is_st=False, tradable=True, trade_status="traded")
                                    for r in self.data["evidence"]}),
            valid_until=(self.now + timedelta(days=2)).isoformat(),
        )

    def test_shared_placeholders_do_not_confirm_identity_or_risk(self):
        permit = self.permit_fixture("daily")
        entity = self.data["evidence"][0]["entity_id"]
        for field, marker in (("name", "未知"), ("sector", "未分类"), ("name", "ＮａＮ"),
                              ("sector", "暂无"), ("sector", "未提供")):
            data, grant = deepcopy(self.data), deepcopy(permit)
            grant["master"]["securities"][entity][field] = data["evidence"][0][field] = marker
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "名称或板块"):
                analyze(data, self.ref, self.now, grant)
        for name, marker in (("市场", "未核实"), ("板块", "Ｎ／Ａ"), ("公告", "待确认"),
                             ("市场", "市场硬风险"), ("市场", "市场风险证据不足"),
                             ("板块", "板块风险证据不足"), ("板块", "板块硬风险"),
                             ("公告", "公告硬风险"), ("公告", "公 告 风 险 证 据 不 足"),
                             ("板块", "公告硬风险；板块风险证据不足"),
                             ("板块", "触发硬风险"), ("公告", "停牌")):
            data = deepcopy(self.data)
            ev = data["evidence"][0]
            if name == "公告":
                item = dict(entity_id=entity, title=marker, known_at=ev["known_at"],
                            published_at=self.ref["session_close"], blocked=False)
                ev["announcements"]["items"] = [item | {"title": "合成普通公告"}, item]
            else:
                item = data["market"]["risk"] if name == "市场" else ev["sector_risk"]
                item["reason"] = marker
            for hard, expected in ((False, "observe"), (True, "blocked")):
                item["blocked"] = hard
                row = analyze(data, self.ref, self.now, permit)["rows"][0]
                with self.subTest(name=name, hard=hard):
                    self.assertEqual(row["status"], expected)
                    risk = next(line for line in row["risk"] if line[0] == name)
                    self.assertEqual(risk[1], "block" if hard else "unknown")
                    if not hard:
                        self.assertNotIn(marker, risk[2])
                    self.assertNotIn("普通公告", risk[2])
                    if not hard:
                        # Unknown text from a previous run is not positive evidence.
                        item["title" if name == "公告" else "reason"] = risk[2]
                        again = analyze(data, self.ref, self.now, permit)["rows"][0]
                        self.assertEqual(again["status"], "observe")

    def test_authorization_is_bound_to_batch_sources_use_and_time(self):
        permit = self.permit_fixture("daily")
        run = analyze(self.data, self.ref, self.now, permit)
        self.assertEqual(run["authorization_ref"], permit["evidence_ref"])
        for bad in [
            None, permit | {"mode": "historical"}, permit | {"trade_date": "2020-01-01"},
            permit | {"batch_id": "other"}, permit | {"sources": permit["sources"][:-1]},
            permit | {"local_analysis_and_archive": False}, permit | {"valid_until": self.now.isoformat()},
        ]:
            with self.subTest(permit=bad), self.assertRaises(ValueError):
                analyze(self.data, self.ref, self.now, bad)
        self.data["master_source"] = "合成名册"
        permit["sources"].append("合成名册")
        with self.assertRaises(ValueError):
            analyze(self.data, self.ref, self.now, permit)

    def test_exact_price_ratio_and_market_thresholds_do_not_add_false_signals(self):
        first = self.data["evidence"][0]
        entity = first["entity_id"]
        factors = first["factors"]
        factors.update(dict.fromkeys(factors, 0), positionScore=50, trendScore=60,
                       maAlignmentScore=55, riskScore=20)
        quote = next(o["payload"] for o in self.data["observations"] if o["entity_id"] == entity)
        self.ref["reference_closes"][entity] = quote["reference_close_cny"] = 60
        for close, expected, score in [
            (61, "eligible", 65), (Decimal("60." + "9" * 45), "no_match", 35)
        ]:
            with self.subTest(close=close):
                self.ref["closes"][entity] = quote["close_cny_unadjusted"] = close
                row = self.rows(self.data)[entity]
                self.assertEqual((row["status"], row["rules"][1]["score"]), (expected, score))
        factors.update(dict.fromkeys(factors, 0), fundFlowScore=100, riskScore=20,
                       oversoldScore=100, reversalScore=100, momentumScore=100,
                       turnoverQualityScore=100, closeStrengthScore=0)
        market = self.data["market"]["scores"]
        market.update(dict.fromkeys(market, 75), riskScore=0)
        for breadth, status in [(75, "eligible"), (Decimal("74." + "9" * 45), "no_match"),
                                (Decimal("1e-500000"), "observe")]:
            with self.subTest(breadth=breadth):
                market["breadthScore"] = breadth
                self.assertEqual(self.rows(self.data)[entity]["status"], status)

    def test_daily_expires_while_permitted_history_remains_separate(self):
        daily = self.permit_fixture("daily")
        first = analyze(self.data, self.ref, self.now, daily)
        expiry = datetime.fromisoformat(self.data["expires_at"])
        with self.assertRaises(ValueError):
            analyze(self.data, self.ref, expiry, daily)
        history = self.permit_fixture("historical")
        replay = analyze(self.data, self.ref, self.now + timedelta(days=1), history)
        self.assertEqual(replay["mode"], "historical")
        self.assertNotEqual(first["rows"][0]["signal_id"], replay["rows"][0]["signal_id"])
