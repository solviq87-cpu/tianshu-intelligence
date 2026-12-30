"""Fictional pages only, using the normal event archive and research contract."""
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from tests.test_events import event_fixture
from tests.test_workbench import fixture
from tianshu.archive import save
from tianshu.events import ingest_events, public_events
from tianshu.facts import _canonical
from tianshu.pipeline import analyze
from tianshu.research_rules import research_evidence
from tianshu.ths_news import (parse, request, reconcile, link_notice, event_from_evidence, verify_disclosure)


CODE = "990099.SZ"
ENTITY = "SZ:stock:990099"
NOW = datetime.fromisoformat("2020-01-02T15:09:00+08:00")
URL = "https://unit.example.invalid/n/1.shtml"


def ms(clock):
    return int(datetime.fromisoformat(clock + "+08:00").timestamp()*1000)


def notice(detail=False):
    common = dict(seq="007+=", guid="ref", title="虚构公告")
    if detail:
        return parse("notice-detail", dict(seq=common["seq"]), dict(common, report_period="2019Q4",
                     summary=dict(items=[dict(title="摘要", content="不保存正文")]),
                     monthly_report_interpretation=dict(summary_html="<script>ignored</script>")), NOW)
    cursor = "1.577905313535E9"
    return parse("notice-list", dict(thscode=CODE), dict(next_ctime=cursor, total=400,
                 items=[dict(common, date="2020-01-02", pc_url=URL, time=cursor)]), NOW)


class News(TestCase):
    def test_list_detail_is_not_a_dated_announcement_or_full_text(self):
        listing = notice()
        self.assertEqual(listing["next_cursor"], "1.577905313535E9")
        detail = notice(True)["items"][0]
        item = listing["items"][0]
        result = link_notice(item, detail)
        self.assertEqual(result["entity_id"], ENTITY)
        self.assertIsNone(result["published_at"])
        self.assertEqual(result["analysis"]["topics"], ["摘要"])
        self.assertNotIn("script", _canonical(result))
        self.assertNotIn("不保存正文", _canonical(result))
        with self.assertRaises(ValueError):
            link_notice(item, detail | dict(guid="another"))
        with self.assertRaises(ValueError):
            request("notice-detail", dict(seq="../private"))
        with self.assertRaises(ValueError):
            reconcile("notice-list", listing, dict(evidence=[]))

    def test_flash_and_timeline_clocks(self):
        when = ms("2020-01-02T15:08:00")
        flash = dict(seq="0009040000000000001", title="虚构快讯", id="100", encoded_url=URL,
                     create_time_ms=when, update_time_ms=when)
        params = dict(seq="0", tag_id=21103)
        page = parse("flash-list", params, dict(items=[flash]), NOW)
        self.assertIsNone(page["items"][0]["published_at"])
        self.assertEqual(page["next_cursor"], flash["seq"])
        self.assertNotIn("entity_id", page["items"][0])
        for bad in (params | {"tag_id": 21107}, params | {"seq": str(2**63)}):
            with self.assertRaises(ValueError):
                request("flash-list", bad)
        news = dict(title="虚构风险报道", id="1_2", source="unit-press", jump_url=URL, publish_time_ms=when)
        timeline = dict(thscode=CODE, offset="first")
        for bad in ({"publish_time_ms": when//1000}, {"publish_time_ms": when + 60001},
                    {"jump_url": URL + "?key=hidden"}):
            with self.assertRaises(ValueError):
                parse("stock-timeline-list", timeline, dict(items=[news | bad], has_more=False), NOW)
        data, ref, permit = fixture("daily")
        run = analyze(data, ref, NOW, permit)
        batch, grant = event_fixture(run)
        folder = self.enterContext(TemporaryDirectory())
        db = Path(folder) / "archive.sqlite"
        save(db, run, NOW)
        template = batch["events"][0]
        review = {k: v for k, v in template.items() if k not in (
            "known_at", "received_time", "url", "kind", "title")}
        review["source"] = "unit-press"
        result = parse("stock-timeline-list", timeline, dict(items=[news], has_more=True, offset="123.456"), NOW)
        reconcile("stock-timeline-list", result, data)
        item = result["items"][0]
        with self.assertRaises(ValueError):
            event_from_evidence(item, review | dict(source="unit-notices"), grant, NOW)
        event = event_from_evidence(item, review, grant, NOW)
        self.assertEqual(event["kind"], "report")
        self.assertEqual(ingest_events(db, batch | dict(events=[event]), grant, NOW), 1)
        updated = NOW + timedelta(seconds=3)
        item2 = parse("stock-timeline-list", timeline, dict(items=[news | dict(id="1_3", jump_url=URL+"2",
                      publish_time_ms=when + 61000)], has_more=False), updated)["items"][0]
        review.update(previous_id=event["event_id"], event_id="update", action="correct",
                      published_at=(NOW + timedelta(seconds=1)).isoformat())
        corrected = event_from_evidence(item2, review, grant, updated)
        self.assertEqual(ingest_events(db, batch | dict(events=[corrected]), grant, updated), 1)
        self.assertEqual([x["action"] for x in public_events(db, updated, False)], ["correct", "publish"])


class Disclosures(TestCase):
    def test_statement_dates_percentage_and_dated_research(self):
        end = ms("2019-12-31T00:00:00")
        row = dict(thscode=CODE, ticker=CODE[:6], fiscal_year=2019, fiscal_period="FY", period="annual",
                   currency="CNY", period_end_ms=end, report_date_ms=ms("2020-01-02T00:00:00"),
                   operating_income=1000000, net_profit=None)
        params = dict(thscode=CODE, period="annual", start=end, end=end)
        for kind in ("cash-flow-statements", "balance-sheets", "income-statements"):
            statement = parse(kind, params, dict(timestamp=end, item=[row]), NOW)["items"][0]
            self.assertEqual(statement["disclosed_on"], "2020-01-02")
        self.assertIsNone(statement["amounts_cny"]["net_profit"])
        for bad in ({"currency": "USD"}, {"report_date_ms": end-1}, {"fiscal_year": 2018}):
            with self.assertRaises(ValueError):
                parse("income-statements", params, dict(timestamp=end, item=[row | bad]), NOW)
        with self.assertRaises(ValueError):
            request("income-statements", params | dict(limit=1))
        groups = [dict(ability=k, indicators=[]) for k in ("growth", "profitability", "solvency", "operation", "cash-flow")]
        groups[1]["indicators"].append(dict(index_id="index_weighted_avg_roe", value="12.3400"))
        query = dict(thscode=CODE, report="2019-4")
        indicator = parse("financial-indicators", query, dict(query, abilities=groups), NOW)["items"][0]
        self.assertIn("12.3400", _canonical(indicator))
        stamp = NOW.isoformat()
        packet = dict(schema_version=0, entity_id=ENTITY, source="unit-local", quality="available",
                      received_time=stamp, source_time=stamp, payload=dict(entity_id=ENTITY, trade_date="2020-01-02",
                      batch_id="sample", known_at=stamp, recorded_at=stamp, upstream="unit-research",
                      field="roe_pct", value=Decimal("12.34"), unit="percent", evidence_ref="dated-document",
                      observed_at="2020-01-02T14:30:00+08:00"))
        checked = verify_disclosure(indicator, statement, packet)
        self.assertEqual(research_evidence([checked], ENTITY, "2020-01-02", NOW)["roe_pct"][0], Decimal("12.34"))
        with self.assertRaises(ValueError):
            verify_disclosure(indicator, statement | dict(disclosed_on=None), packet)
        from tianshu.ths_news import reconcile_batch
        snapshot = dict(evidence=[dict(entity_id=ENTITY, research=[packet])])
        reports = dict(kind="income-statements", items=[statement])
        readings = dict(kind="financial-indicators", items=[indicator])
        other = dict(statement, report="2019-3")
        ambiguous = [dict(reports, items=[other, statement]), readings]
        with self.assertRaisesRegex(ValueError, "多个报告期"):
            reconcile_batch(ambiguous, snapshot, "unit-research")
        # An unrelated source and a report with no observed date make
        # no claim about the named observation. No value is supplied.
        reconcile_batch(ambiguous, snapshot, "unit-other")
        packet["payload"]["value"] = 27
        reconcile_batch([dict(reports, items=[dict(statement, disclosed_on=None)]), readings],
                        snapshot, "unit-research")
        self.assertEqual(packet["payload"]["value"], 27)
        packet["payload"]["known_at"] = (NOW - timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "获知时间"):
            reconcile_batch([reports, readings], snapshot, "unit-research")

    def test_negative_and_absent_pe_no_historical_timestamp(self):
        codes = dict(thscodes=CODE + ",600000.SH")
        items = [dict(thscode=code, ticker=code[:6], pe_ttm=value)
                 for code, value in zip(codes["thscodes"].split(","), (-5, None))]
        data = dict(total=2, item=items, timestamp=ms("2020-01-02T15:00:00"))
        rows = parse("valuations-snapshot", codes, data, NOW)["items"]
        self.assertEqual([row["pe_ttm"] for row in rows], [-5, None])
        self.assertTrue(all(row["observed_at"] is None for row in rows))
        with self.assertRaises(ValueError):
            parse("valuations-snapshot", codes, data | dict(item=items[::-1]), NOW)
