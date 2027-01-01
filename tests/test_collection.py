"""The only network here is a disposable HTTP source on 127.0.0.1."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread, Event
from urllib.parse import parse_qs, urlsplit
from unittest import TestCase
from unittest.mock import patch

from tests.test_review import with_next
from tianshu.archive import list_runs
from tianshu.collection import Reader, RequestPending, validate
from tianshu.operations import verify_archive
from tianshu.outbox import public_outbox
from tianshu.review import public_reviews
from tianshu.scheduler import run


@contextmanager
def feeds(values, calls):
    class Endpoint(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            u = urlsplit(self.path)
            key = u.path[1:]
            query = parse_qs(u.query)
            calls.append((key, query))
            answer = values[key]
            if callable(answer):
                answer = answer(query)
            mime, status, retry = "application/json", 200, None
            if isinstance(answer, tuple) and len(answer) == 3:
                status, retry, answer = answer
            elif isinstance(answer, tuple):
                mime, answer = answer
            if type(answer) is int:
                self.send_response(answer)
                if answer in (429, 503) and mime.isdigit():
                    self.send_header("Retry-After", mime)
                self.send_header("Location", "/daily")
                self.end_headers()
                return
            payload = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
            self.send_response(status)
            if retry is not None:
                self.send_header("Retry-After", retry)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Endpoint) as http:
        t = Thread(target=http.serve_forever, args=(0.01,), daemon=True)
        t.start()
        try:
            yield f"http://127.0.0.1:{http.server_port}/"
        finally:
            http.shutdown()
            t.join(4)


def endpoint(url, source, upstream):
    return dict(url=url, source=source, upstream=upstream, daily_limit=12, min_interval_ms=0)


def inputs(url):
    data, ref, rights, at = with_next()
    routes = dict(context=endpoint(url+"context", rights["calendar"]["source"], rights["master"]["source"]),
                  daily=endpoint(url+"daily", ref["source"], ref["quote_origin"]["upstream"]),
                  reference=endpoint(url+"reference", ref["benchmark"]["source"], ref["benchmark"]["upstream"]))
    plan = {k: rights[k] for k in ("batch_id", "sources", "evidence_ref", "local_analysis_and_archive")}
    plan.update(routes=routes, valid_from=(at-timedelta(days=2)).isoformat(),
                valid_until=(at+timedelta(days=2)).isoformat(), no_added_cost=True, automated_collection=True,
                timeout_ms=3000, max_bytes=100000, daily_at="15:08:00", retry_seconds=3)
    return plan, dict(context={k: rights[k] for k in ("calendar", "master")},
                      daily=dict(snapshot=data, quote_origin=ref["quote_origin"]),
                      reference={k: v for k, v in ref.items() if k not in ("batch_id", "source", "quote_origin")}), at


class CollectionTests(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory()))/"office.sqlite"
        self.values, self.calls = {}, []
        url = self.enterContext(feeds(self.values, self.calls))
        self.plan, data, self.at = inputs(url)
        self.values.update(data)

    def cycle(self):
        return run(self.db, self.plan, clock=lambda: self.at, once=True)

    def enable_backup(self, kind):
        backup = kind + "_fallback"
        source, upstream = "unit-alt-" + kind, "unit-origin-" + kind
        self.plan["sources"].extend([source, upstream])
        routes = self.plan["routes"]
        routes[backup] = endpoint(routes[kind]["url"] + "_fallback", source, upstream)
        value = self.values[backup] = deepcopy(self.values[kind])
        if kind == "daily":
            value["quote_origin"].update(upstream=upstream, evidence_ref="unit-quote-alt")
            for packet in value["snapshot"]["observations"]:
                packet["source"] = source
        else:
            value["benchmark"].update(source=source, upstream=upstream, evidence_ref="unit-price-alt")
        return routes[backup]

    def test_failed_leg_uses_its_own_approved_backup_and_restart_preserves_first_receipt(self):
        daily = self.enable_backup("daily")
        reference = self.enable_backup("reference")
        self.values.update(daily=429, reference=503)
        with patch("tianshu.auto_close.save", side_effect=ValueError("中断")):
            self.assertEqual(self.cycle()["close"]["state"], "rejected")
        first = self.at
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle()["close"]["eligible"], 1)
        self.assertEqual([k for k, _ in self.calls],
                         ["context", "daily", "daily_fallback", "reference", "reference_fallback"])
        decision, = list_runs(self.db, self.at)
        self.assertEqual(datetime.fromisoformat(decision["as_of"]), first)
        self.assertEqual((decision["source"], decision["benchmark_source"]),
                         (daily["source"], reference["source"]))
        state = Reader(self.db, self.plan, lambda: self.at).state
        for key in self.plan["routes"].values():
            self.assertEqual(state["budgets"][key["upstream"]]["count"], 1)
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_backup_never_bypasses_independence_revocation_or_conflict(self):
        daily = self.enable_backup("daily")
        ref = self.enable_backup("reference")
        for upstream in ("unit-secondary", "UNIT-PRIMARY", ref["upstream"]):
            with patch.dict(daily, upstream=upstream), self.assertRaises(ValueError):
                self.cycle()
        with patch.dict(daily, url=ref["url"].replace("/reference", "/./reference")), self.assertRaises(ValueError):
            self.cycle()
        self.assertFalse(self.calls)
        # Revoke at the failed primary request, before the fallback can spend its budget.
        with patch.dict(self.values, daily=429):
            run(self.db, self.plan, once=True, clock=lambda: self.at, current=lambda: len(self.calls) < 2)
        self.assertEqual([k for k, _ in self.calls], ["context", "daily"])
        self.at += timedelta(seconds=4)
        with patch.dict(self.values, daily=self.values["daily_fallback"]):
            self.assertEqual(self.cycle()["close"]["state"], "rejected")
        self.at += timedelta(seconds=8)
        self.values["reference"]["closes"]["SZ:stock:990099"] += 1
        self.assertEqual(self.cycle()["close"]["state"], "conflict")
        self.assertEqual([k for k, _ in self.calls], ["context", "daily", "daily", "daily", "reference"])
        self.assertFalse(self.db.exists())

    def test_background_http_close_freezes_once_and_recovers_partial_response(self):
        ref = self.values["reference"]
        self.values["reference"] = 429
        self.at -= timedelta(seconds=1)
        self.assertEqual(self.cycle()["state"], "waiting")
        self.assertFalse(self.calls)
        self.at += timedelta(seconds=1)
        self.assertEqual(self.cycle()["close"]["state"], "rate_limit")
        self.assertFalse(self.db.exists())
        self.values["reference"] = ref
        self.at += timedelta(seconds=1)
        self.assertEqual(self.cycle()["close"]["state"], "rate_limit")
        self.at += timedelta(seconds=2)
        first = self.at
        with patch("tianshu.auto_close.save", side_effect=ValueError("中断")):
            self.assertEqual(self.cycle()["close"]["state"], "rejected")
        self.assertEqual(verify_archive(self.db)["runs"], 0)
        self.at += timedelta(seconds=9)
        result = self.cycle()["close"]
        self.assertEqual((result["state"], result["eligible"]), ("resume", 1))
        self.assertEqual(self.cycle()["close"]["state"], "complete")
        self.assertEqual([k for k,q in self.calls], ["context", "daily", "reference", "reference"])
        for _, query in self.calls:
            self.assertEqual(query, dict(mode=["daily"], trade_date=["2026-09-30"], batch_id=["test-only"]))
        decision, = list_runs(self.db, self.at)
        self.assertEqual(datetime.fromisoformat(decision["as_of"]), first)
        review, = public_reviews(self.db, self.at, False)
        self.assertEqual((review["state"], review["next_date"]), ("已冻结", "2026-10-08"))
        self.assertEqual(len(public_outbox(self.db, self.at, False)["items"]), 1)
        self.assertNotIn("private-", json.dumps(result))

    def test_late_close_proofs_retry_only_the_incomplete_original_route(self):
        self.enable_backup("daily")
        self.enable_backup("reference")
        daily = self.values["daily"]
        snapshot = daily["snapshot"]
        proof = self.values["reference"]["benchmark"]
        for route, record, field in (
                ("daily", snapshot, "calendar_source"), ("daily", snapshot, "master_source"),
                ("daily", snapshot["market"], "source"), ("daily", daily["quote_origin"], "evidence_ref"),
                ("reference", proof, "source_time"), ("reference", proof, "known_at"),
                ("reference", proof, "evidence_ref")):
            with patch.dict(record):
                del record[field]
                job = self.cycle()["close"]
            self.assertEqual(job["state"], "rejected")
            self.assertNotIn(route, Reader(self.db, self.plan, lambda: self.at).state["receipts"])
            self.at = datetime.fromisoformat(job["next"])
        with patch.dict(self.values, reference=503):
            job = self.cycle()["close"]
        self.assertEqual(job["state"], "unavailable")
        self.at = datetime.fromisoformat(job["next"])
        self.assertEqual(self.cycle()["close"]["state"], "new")
        self.assertEqual(self.cycle()["close"]["state"], "complete")
        self.assertEqual([k for k, _ in self.calls], ["context"] + ["daily"] * 5 + ["reference"] * 5)
        self.assertEqual(verify_archive(self.db)["runs"], 1)
        self.assertEqual(len(public_reviews(self.db, self.at, False)), 1)

    def test_observation_only_master_and_next_session_never_pin_or_spend_a_reference(self):
        feed = "AShareAPI"
        self.plan["sources"].append(feed)
        master = self.values["context"]["master"]
        payload = self.values["daily"]["snapshot"]["market"]["next_session"]["payload"]
        for key, record, field in (("context", master, "source"), ("daily", payload, "upstream")):
            with patch.dict(record, {field: feed}):
                result = self.cycle()["close"]
            self.assertEqual(result["state"], "rejected")
            self.assertNotIn(key, Reader(self.db, self.plan, lambda: self.at).state["receipts"])
            self.at = datetime.fromisoformat(result["next"])
        self.assertEqual(self.cycle()["close"]["eligible"], 1)
        self.assertEqual([k for k, _ in self.calls], ["context", "context", "daily", "daily", "reference"])

    def test_unlicensed_daily_evidence_never_freezes_or_spends_reference_budget(self):
        self.enable_backup("daily")
        snapshot = self.values["daily"]["snapshot"]
        packet = snapshot["market"]["next_session"]
        stock, = snapshot["evidence"]
        for record, field in ((packet["payload"], "upstream"), (packet, "source"),
                              (stock, "source"), (stock["announcements"], "source")):
            with self.subTest(field=field), patch.dict(record, {field: "unit-unapproved"}):
                result = self.cycle()["close"]
                self.assertEqual(result["state"], "rejected")
                self.assertEqual(set(Reader(self.db, self.plan, lambda: self.at).state["receipts"]), {"context"})
                self.assertFalse(self.db.exists())
                self.at = datetime.fromisoformat(result["next"])
        self.assertEqual(self.cycle()["close"]["eligible"], 1)
        self.assertEqual(self.cycle()["close"]["state"], "complete")
        self.assertEqual([k for k, _ in self.calls], ["context"] + ["daily"] * 5 + ["reference"])
        saved, = list_runs(self.db, self.at)
        review, = public_reviews(self.db, self.at, False)
        self.assertEqual(saved["rows"][0]["signal_id"], review["rows"][0]["signal_id"])

    def test_stale_prices_are_not_final_receipts_even_when_both_prices_are_present(self):
        self.enable_backup("daily")
        row, = self.values["daily"]["snapshot"]["observations"]
        with patch.dict(row, quality="stale"):
            job = self.cycle()["close"]
        self.assertEqual((job["state"], job["stage"]), ("rejected", "daily"))
        self.assertEqual(set(Reader(self.db, self.plan, lambda: self.at).state["receipts"]), {"context"})
        self.assertFalse(self.db.exists())
        self.at = datetime.fromisoformat(job["next"])
        self.assertEqual(self.cycle()["close"]["eligible"], 1)
        self.assertEqual(self.cycle()["close"]["state"], "complete")
        self.assertEqual([k for k, _ in self.calls], ["context", "daily", "daily", "reference"])
        self.assertEqual(len(public_reviews(self.db, self.at, False)), 1)

    def test_null_prices_are_not_receipts_or_a_reason_to_switch_sources(self):
        self.enable_backup("daily")
        self.enable_backup("reference")
        row, = self.values["daily"]["snapshot"]["observations"]
        ref, stock = self.values["reference"], row["entity_id"]
        for route, record, field in (
                ("daily", row, "source_time"),
                ("daily", row["payload"], "close_cny_unadjusted"),
                ("daily", row["payload"], "reference_close_cny"),
                ("reference", ref["closes"], stock),
                ("reference", ref["reference_closes"], stock)):
            with patch.dict(record, {field: None}):
                job = self.cycle()["close"]
            self.assertEqual(job["state"], "rejected")
            self.assertNotIn(route, Reader(self.db, self.plan, lambda: self.at).state["receipts"])
            self.at = datetime.fromisoformat(job["next"])
        self.assertEqual(self.cycle()["close"]["state"], "new")
        self.assertEqual([k for k, _ in self.calls], ["context"] + ["daily"] * 4 + ["reference"] * 3)
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_contradictory_final_reference_clocks_cannot_be_replaced_on_retry(self):
        self.enable_backup("reference")
        proof = self.values["reference"]["benchmark"]
        with patch.dict(proof, known_at=proof["source_time"]):
            self.assertEqual(self.cycle()["close"]["state"], "conflict")
        self.at += timedelta(minutes=1)
        self.assertEqual(self.cycle()["close"]["state"], "conflict")
        self.assertEqual([k for k, _ in self.calls], ["context", "daily", "reference"])
        self.assertFalse(self.db.exists())

    def test_reference_not_known_by_its_own_cutoff_remains_a_conflict(self):
        proof = self.values["reference"]["benchmark"]
        with patch.dict(proof, known_at=(self.at + timedelta(seconds=1)).isoformat()):
            self.assertEqual(self.cycle()["close"]["state"], "conflict")
        self.at += timedelta(minutes=5)
        self.assertEqual(self.cycle()["close"]["state"], "conflict")
        self.assertEqual([k for k, _ in self.calls], ["context", "daily", "reference"])
        self.assertFalse(self.db.exists())

    def test_no_network_without_rights_or_before_close_and_no_following_redirects(self):
        for change in (dict(no_added_cost=1), dict(automated_collection=False), dict(valid_until=self.at.isoformat()),
                       dict(local_analysis_and_archive=False), dict(daily_at="11:00")):
            with self.assertRaises(ValueError):
                run(self.db, self.plan | change, once=True, clock=lambda: self.at)
        route = self.plan["routes"]["reference"]
        for change in (dict(upstream="unit-primary"), dict(url="http://example.invalid/reader"),
                       dict(url="https://example.invalid/p?secret=x"), dict(daily_limit=0)):
            plan = deepcopy(self.plan)
            plan["routes"]["reference"] = route | change
            with self.assertRaises(ValueError):
                run(self.db, plan, once=True, clock=lambda: self.at)
        self.assertFalse(self.calls)
        self.values["context"] = 302
        self.assertEqual(self.cycle()["close"]["state"], "rejected")
        self.assertEqual(len(self.calls), 1)
        self.at += timedelta(seconds=4)
        self.values["context"] = b'{"x":1,"x":2}'
        self.assertEqual(self.cycle()["close"]["state"], "rejected")
        self.assertFalse(self.db.exists())

    def test_one_worker_works_without_browser_and_does_not_replay_next_day(self):
        stop = Event()
        seen = []
        def report(result):
            seen.append(result)
            with self.assertRaises(ValueError):
                self.cycle()
            if len(seen) == 2:
                stop.set()
        self.at -= timedelta(seconds=1)
        def tick(seconds):
            self.at += timedelta(seconds=seconds)
        with patch.object(stop, "wait", tick):
            run(self.db, self.plan, clock=lambda: self.at, stop=stop, report=report)
        self.assertEqual(seen[0]["state"], "waiting")
        self.assertEqual(seen[1]["close"]["state"], "new")
        self.assertEqual(self.at.time().isoformat(), "15:08:00")
        self.at += timedelta(days=1)
        self.assertEqual(self.cycle()["state"], "closed")
        self.assertEqual(len(self.calls), 3)

    def test_revoke_during_connect_blocks_the_reference_query_and_its_backup(self):
        self.enable_backup("reference")
        valid = True
        reader = Reader(self.db, self.plan, lambda: self.at, lambda: valid)

        def revoke():
            nonlocal valid
            valid = False

        with patch("tianshu.collection.HTTPConnection") as connect:
            client = connect.return_value
            client.connect.side_effect = revoke
            with self.assertRaisesRegex(ValueError, "采集配置或许可已变更"):
                reader.request("reference", "daily")
            client.connect.assert_called_once()
            client.request.assert_not_called()
            client.close.assert_called_once()
        self.assertEqual(reader.state["receipts"], {})
        self.assertEqual(sum(v["count"] for v in reader.state["budgets"].values()), 1)

    def test_subscription_end_during_connect_does_not_send_query(self):
        self.plan["routes"]["events"] = endpoint(self.plan["routes"]["daily"]["url"] + "-news",
                                                "unit-notices", "unit-notices-origin")
        self.plan["sources"].extend(["unit-notices", "unit-notices-origin"])
        self.plan["events"] = dict(start_at="08:00", end_at="15:08:01", interval_seconds=60,
                                   start_date="2026-09-29", official_sources=[])
        reader = Reader(self.db, self.plan, lambda: self.at)

        def delayed():
            self.at += timedelta(seconds=1)

        with patch("tianshu.collection.HTTPConnection") as connect:
            client = connect.return_value
            client.connect.side_effect = delayed
            with self.assertRaisesRegex(ValueError, "建连期间已过公告订阅时段"):
                reader.request("events", "daily", start_date="2026-09-29", after=0)
            client.connect.assert_called_once()
            client.request.assert_not_called()
            client.close.assert_called_once()

    def test_revocation_during_collection_and_conflict_stop(self):
        valid = True
        context = self.values["context"]

        def revoke(query):
            nonlocal valid
            valid = False
            return context

        self.values["context"] = revoke
        run(self.db, self.plan, once=True, clock=lambda: self.at, current=lambda: valid)
        self.assertEqual([k for k, q in self.calls], ["context"])
        self.values["context"] = context
        self.at += timedelta(seconds=4)
        self.values["reference"]["closes"]["SZ:stock:990099"] += 1
        self.assertEqual(self.cycle()["close"]["state"], "conflict")
        self.at += timedelta(minutes=1)
        self.assertEqual(self.cycle()["close"]["state"], "conflict")
        self.assertEqual(len(self.calls), 4)
        self.assertFalse(self.db.exists())

    def test_next_open_day_does_not_overwrite_prior_receipts(self):
        self.plan["valid_until"] = (self.at+timedelta(days=12)).isoformat()
        self.cycle()
        path = Reader(self.db, self.plan, lambda: self.at).path
        audit = path.read_bytes()
        self.at += timedelta(days=8)
        self.assertEqual(self.cycle()["close"]["state"], "rejected")
        self.assertEqual(path.with_name(path.name + ".2026-09-30").read_bytes(), audit)
        self.assertEqual(self.calls[-1][1]["trade_date"], ["2026-10-08"])
        self.assertEqual(verify_archive(self.db)["runs"], 1)

    def test_reserved_quota_and_tamper_check_survive_restart(self):
        self.plan["routes"]["reference"]["daily_limit"] = 1
        self.values["reference"] = 429
        self.cycle()
        self.at += timedelta(seconds=4)
        self.assertEqual(self.cycle()["close"]["state"], "rate_limit")
        self.assertEqual(len(self.calls), 3)
        path = Reader(self.db, self.plan, lambda: self.at).path
        path.write_text("{}")
        with self.assertRaises(ValueError):
            self.cycle()
        self.assertEqual(len(self.calls), 3)

    def test_provider_aliases_share_the_existing_journal_and_cannot_price_themselves(self):
        routes = self.plan["routes"]
        names = ("push2.eastmoney.com", "push2his.eastmoney.com")
        self.plan["sources"].extend(names)
        routes["daily"].update(upstream=names[0])
        with patch.dict(routes["reference"], upstream=names[1]), self.assertRaisesRegex(ValueError, "共用"):
            validate(self.plan)
        with patch.dict(routes["reference"], url="https://push2his.eastmoney.com/x"), self.assertRaisesRegex(
                ValueError, "上游"):
            validate(self.plan)
        routes["context"].update(upstream=names[1])
        with patch.dict(routes["context"], daily_limit=1), self.assertRaisesRegex(ValueError, "额度"):
            validate(self.plan)
        old = Reader(self.db, self.plan, lambda: self.at)
        old.state["budgets"] = {n: dict(count=6, last=self.at.isoformat()) for n in names}
        old.save()
        current = Reader(self.db, self.plan, lambda: self.at)
        self.assertEqual(current.state["budgets"]["eastmoney"]["count"], 12)
        with self.assertRaises(ConnectionRefusedError):
            current.request("daily", "daily")
        self.assertFalse(self.calls)

    def test_provider_function_renames_cannot_confirm_their_own_quotes(self):
        from tools.verify_daily import _source_id

        groups = {"eastmoney": ("stock_zh_a_hist", "stock_zh_a_hist_em", "akshare.stock_zh_a_spot_em",
                                "stock_individual_fund_flow", "ak.stock_individual_fund_flow_rank()",
                                "stock_concept_fund_flow_hist", "stock_main_fund_flow", "stock_market_fund_flow",
                                "stock_sector_fund_flow_hist", "stock_sector_fund_flow_rank",
                                "stock_sector_fund_flow_summary", "index_zh_daily_em", "stock_em_ggcg",
                                "ak.index_zh_a_hist()", "index_zh_hist_em", "stock_profit_forecast",
                                "ak.stock_zh_a_hist_min_em", "stock_changes_em", "stock_zt_pool_em",
                                "stock_board_industry_name_em", "akshare.stock_zh_a_spot_em()",
                                "akshare.stock.quote.stock_hist_em.stock_zh_a_hist_em",
                                "stock_zh_a_hist_em()", "akshare-spot-em", "akshare-day-em", "eastmoney-clist"),
                  "sina": ("stock_zh_a_spot_sina", "stock_zh_a_spot", "stock_zh_a_minute",
                           "stock_zh_kcb_spot", "stock_zh_kcb_daily", "stock_zh_index_daily", "index_zh_spot_sina",
                           "stock_restricted_shares"),
                  "sse": ("stock_sse_deal_daily", "stock_deal_daily_sse"),
                  "szse": ("stock_szse_summary", "stock_summary_szse"),
                  "cninfo": ("stock_hold_change_cninfo", "stock_share_change_all_cninfo"),
                  "tdx": ("tdx-tq", "tqcenter", "tq.get_pricevol", "tqcenter.tq.get_market_snapshot",
                          "TQ", "tqcenter.get_market_data", "tq.get_market_data()", "tq.get_pricevol()", "tdx-tq-day"),
                  "fuyao.aicubes.cn": ("stock_fund_flow_individual", "stock_fund_flow_big_deal",
                                       "stock_fund_flow_concept", "stock_fund_flow_industry",
                                       "stock_fund_flow_individual_ths", "stock_fund_flow_concept_ths",
                                       "stock_fund_flow_big_deal_ths", "akshare.stock_fund_flow_industry_ths()"),
                  "tencent": ("stock_zh_a_spot_tx", "stock_zh_a_tick_tx_js", "stock_zh_ah_daily",
                              "stock_zh_ah_name", "stock_zh_ah_spot"),
                  "xueqiu": ("stock_individual_spot_xq",)}
        routes = self.plan["routes"]
        for provider, aliases in groups.items():
            self.plan["sources"].extend((provider, *aliases))
            for name in aliases:
                with self.subTest(name=name):
                    self.assertEqual(_source_id(name), provider)
                    with patch.dict(routes["daily"], upstream=name), patch.dict(
                            routes["reference"], upstream=provider), self.assertRaisesRegex(ValueError, "共用"):
                        validate(self.plan)
        with patch.dict(routes["daily"], upstream="stock_zh_a_hist_em"), patch.dict(
                routes["reference"], upstream="stock_zh_a_spot_sina"):
            validate(self.plan)

    def test_pre_rename_fund_budgets_keep_the_two_providers_separate_after_restart(self):
        reader = Reader(self.db, self.plan, lambda: self.at)
        reader.state["budgets"] = {
            "stock_individual_fund_flow": dict(count=5, last=self.at.isoformat()),
            "ak.stock_fund_flow_individual_hist_em": dict(count=2, last=self.at.isoformat()),
            "stock_fund_flow_individual": dict(count=3, paused=True),
            "data.10jqka.com.cn": dict(count=6),
        }
        reader.save()
        saved = Reader(self.db, self.plan, lambda: self.at).state["budgets"]
        self.assertEqual(saved, {"eastmoney": dict(count=7, last=self.at.isoformat()),
                                 "fuyao.aicubes.cn": dict(count=9, paused=True)})

    def test_pre_rename_index_pause_cannot_be_evaded_by_switching_to_the_new_label(self):
        self.plan["sources"].extend(["index_zh_hist_em", "index_zh_a_hist"])
        routes = self.plan["routes"]
        routes["daily"]["upstream"] = "index_zh_hist_em"
        with patch.dict(routes["reference"], upstream="index_zh_a_hist"), self.assertRaisesRegex(ValueError, "共用"):
            validate(self.plan)
        reader = Reader(self.db, self.plan, lambda: self.at)
        reader.state["budgets"] = {"index_zh_a_hist": dict(count=12, paused=True),
                                  "index_zh_hist_em": dict(count=1)}
        reader.save()
        recovered = Reader(self.db, self.plan, lambda: self.at)
        self.assertEqual(recovered.state["budgets"], {"eastmoney": dict(count=13, paused=True)})
        with self.assertRaises(ConnectionRefusedError):
            recovered.request("daily", "daily")
        self.assertFalse(self.calls)

    def test_same_upstream_interval_waits_without_spending_backup(self):
        self.enable_backup("daily")
        routes = self.plan["routes"]
        routes["context"].update(upstream=routes["daily"]["upstream"], min_interval_ms=1000)
        routes["daily"].update(min_interval_ms=1000)
        first = self.cycle()["close"]
        self.assertEqual(first["state"], "waiting")
        self.assertEqual(datetime.fromisoformat(first["next"]), self.at+timedelta(seconds=1))
        self.at += timedelta(milliseconds=999)
        self.assertEqual(self.cycle()["close"], first)
        self.assertEqual([k for k, _ in self.calls], ["context"])
        self.at += timedelta(milliseconds=1)
        self.assertEqual(self.cycle()["close"]["eligible"], 1)
        self.assertEqual([k for k, _ in self.calls], ["context", "daily", "reference"])

    def test_temporary_outage_with_server_wait_must_also_pause_the_upstream(self):
        self.values["context"] = ("43", 503)
        self.assertEqual(self.cycle()["close"]["state"], "rate_limit")
        self.at += timedelta(seconds=42)
        reader = Reader(self.db, self.plan, lambda: self.at)
        with self.assertRaises(RequestPending) as wait:
            reader.request("context", "daily")
        self.assertEqual(wait.exception.due, self.at + timedelta(seconds=1))
        self.assertEqual(len(self.calls), 1)

    def test_retry_after_outlives_a_restart_without_spending_hidden_budget(self):
        routes = self.plan["routes"]
        routes["context"].update(upstream=routes["daily"]["upstream"])
        self.values["context"] = ("17", 429)
        first = self.cycle()["close"]
        self.assertEqual(first["state"], "rate_limit")
        self.at += timedelta(seconds=16)
        reader = Reader(self.db, self.plan, lambda: self.at)
        with self.assertRaises(RequestPending) as waiting:
            reader.request("daily", "daily")
        self.assertEqual(waiting.exception.due, self.at + timedelta(seconds=1))
        self.assertEqual(len(self.calls), 1)
        self.at += timedelta(seconds=1)
        reader.request("daily", "daily")
        self.assertEqual([k for k, _ in self.calls], ["context", "daily"])

    def test_upstream_throttle_is_persistent_and_shared_by_other_routes(self):
        routes = self.plan["routes"]
        routes["context"].update(upstream=routes["daily"]["upstream"])
        self.values["context"] = 429
        current = Reader(self.db, self.plan, lambda: self.at)
        with self.assertRaises(ConnectionRefusedError):
            current.request("context", "daily")
        second = Reader(self.db, self.plan, lambda: self.at)
        with self.assertRaises(RequestPending) as wait:
            second.request("daily", "daily")
        self.assertEqual(wait.exception.due, self.at + timedelta(seconds=3))
        self.assertEqual([k for k, _ in self.calls], ["context"])

    def test_slow_reservation_cannot_shorten_the_shared_interval_after_restart(self):
        from tianshu.collection_state import _replace

        routes = self.plan["routes"]
        routes["context"].update(upstream=routes["daily"]["upstream"], min_interval_ms=1000)
        routes["daily"].update(min_interval_ms=1000)
        start = self.at

        def delay(path, data):
            _replace(path, data)
            if self.at == start:
                self.at += timedelta(milliseconds=400)

        with patch("tianshu.collection._replace", delay):
            Reader(self.db, self.plan, lambda: self.at).request("context", "daily")
        self.at = start + timedelta(milliseconds=1001)
        with self.assertRaises(RequestPending) as waiting:
            Reader(self.db, self.plan, lambda: self.at).request("daily", "daily")
        self.assertEqual(waiting.exception.due, start + timedelta(milliseconds=1400))
        self.at = waiting.exception.due
        Reader(self.db, self.plan, lambda: self.at).request("daily", "daily")
        self.assertEqual([k for k, _ in self.calls], ["context", "daily"])

    def test_unconfirmed_send_keeps_count_and_waits_one_interval_on_first_recovery(self):
        route = self.plan["routes"]["context"]
        route.update(min_interval_ms=1000)
        current = Reader(self.db, self.plan, lambda: self.at)
        current.state["budgets"][route["upstream"]] = dict(count=1, last=self.at.isoformat(), reserved=True)
        current.save()
        self.at += timedelta(seconds=4)
        with self.assertRaises(RequestPending) as wait:
            Reader(self.db, self.plan, lambda: self.at).request("context", "daily")
        self.assertEqual(wait.exception.due, self.at+timedelta(seconds=1))
        self.at = wait.exception.due
        reader = Reader(self.db, self.plan, lambda: self.at)
        reader.request("context", "daily")
        self.assertEqual(reader.state["budgets"][route["upstream"]]["count"], 2)
        self.assertEqual(len(self.calls), 1)
