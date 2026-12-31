"""No provider calls. All HTTP replies and instruments are fictional."""
from datetime import datetime, timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, Thread
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import urlsplit

from tests.test_auto_session import live_profile, wire
from tests.test_collection import feeds
from tests.test_refresh import Clock
from tests.test_session import A, B, C, packet, ts
from tests.test_session_proof import proof_fixture
from tianshu.archive import backup
from tianshu.collection import validate
from tianshu.operations import verify_archive
from tianshu.scheduler import run
from tianshu.session_store import public_session


def stock(key, name):
    return {"代码": key[-6:], "名称": name, "最新价": 101, "涨跌幅": 1, "涨跌额": 1, "最高": 102,
            "最低": 99, "今开": 100, "昨收": 100, "成交量": 10, "成交额": 101000,
            "换手率": 3, "量比": 2, "涨速": -1, "流通市值": 500000000, "总市值": 600000000}


def loopback_tq(case, response):
    calls = []

    class Service(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, request))
            reply = response(request)
            status, data = reply if isinstance(reply, tuple) else (200, json.dumps(reply).encode())
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    temp = case.enterContext(ThreadingHTTPServer(("127.0.0.1", 0), Service))
    worker = Thread(target=temp.serve_forever, args=(.02,), daemon=True)
    worker.start()
    case.addCleanup(worker.join, 3)
    case.addCleanup(temp.shutdown)

    def loopback(host, port, **kwargs):
        case.assertEqual(host, "127.0.0.1")
        target = temp.server_port if port == 17709 else port
        case.assertIn(target, (temp.server_port, int(case.url.rsplit(":", 1)[-1][:-1])))
        return HTTPConnection(host, target, **kwargs)

    case.enterContext(patch("tianshu.collection.HTTPConnection", loopback))
    return calls


class BasicTests(TestCase):
    def setUp(self):
        self.clock = Clock("10:00:01")
        self.db = Path(self.enterContext(TemporaryDirectory())) / "basic.sqlite"
        self.replies, self.calls = {}, []
        self.url = self.enterContext(feeds(self.replies, self.calls))
        snap, permit, _ = proof_fixture()
        snap.update(focus=[B])
        snap["refresh"].update(limits=dict(focus=1, market=2, event=1), batch_size=2,
                               focus_seconds=7, market_minutes=30)
        self.plan = live_profile(self.url, snap, permit)
        self.plan["sources"].extend(["eastmoney", "stock_zh_a_spot_em", "tdx", "tdx-tq"])
        self.routes = self.plan["routes"]
        self.replies["context"] = {k: permit[k] for k in ("calendar", "master", "market_roster")}
        self.replies["context"]["clock_samples"] = snap["clock_samples"]
        self.routes["primary"].update(source="stock_zh_a_spot_em", upstream="eastmoney",
                                      format="akshare-spot-em", version="1.21.3", valid_seconds=60)
        self.table = [stock(A, "合成甲"), stock(B, "合成乙"), stock(C, "合成丙")]
        self.replies["primary"] = self.table
        self.replies["fallback"] = self.fill

    def fill(self, q):
        rows = []
        for key in q["entity_id"]:
            stamp = (self.clock.time - timedelta(seconds=1)).strftime("%H:%M:%S")
            tick = wire(packet(key, stamp, "trade", 102))
            tick["source"], tick["payload"]["upstream"] = "unit-fill", "unit-other"
            rows.append(tick)
        return rows

    def cycle(self):
        return run(self.db, self.plan, clock=self.clock, once=True)["session"]

    def view(self):
        return public_session(self.db, self.clock(), False)

    def test_scheduled_whole_market_never_reloads_per_group_or_focus_on_failure(self):
        budget = self.plan["intraday"]["refresh"]
        del budget["market_minutes"]
        budget.update(market_at=["10:00", "10:04"], batch_size=1, focus_seconds=30)
        del self.routes["fallback"]
        self.replies["primary"] = []
        for stamp, count in (("09:59:59", 0), ("10:00:01", 1), ("10:00:35", 1),
                             ("10:03:58", 1), ("10:04:02", 2), ("10:05:12", 2)):
            self.clock = Clock(stamp)
            if count == 2:
                self.replies["primary"] = self.table
            job = self.cycle()
            self.assertEqual([k for k, _ in self.calls].count("primary"), count, stamp)
            self.assertFalse(job["formal"])
            if stamp == "10:04:02":
                self.assertEqual(job["basic_received"], 3)
        self.assertFalse(any(r.get("basic") or r["price"] for r in self.view()["rows"]))

    def test_whole_table_once_priority_uses_only_independent_source_and_never_sets_a_clock(self):
        first = self.cycle()
        self.assertEqual((first["accepted"], first["basic_received"], first["formal"]), (1, 3, False))
        self.assertEqual([(k, q.get("entity_id")) for k, q in self.calls],
                         [("context", None), ("fallback", [B]), ("primary", None)])
        view = self.view()
        self.assertEqual(view["coverage"]["market"]["received_10m"], 1)
        self.assertEqual((view["coverage"]["untimed"], view["coverage"]["available"]), (2, 1))
        x, y, z = view["rows"]
        self.assertEqual((x["basic"]["value"], x["basic"]["pct"], x["basic"]["speed_raw"]), ("101", "+1.00", "-1"))
        self.assertIsNone(x["source_time"])
        self.assertFalse(x["price"] or x["timely"] or x["formal"])
        self.assertNotIn("origin", x["basic"])
        self.assertNotIn("basic", y)
        self.assertEqual((y["price"], y["source"], y["timely"]), ("102", "unit-fill", True))
        self.calls.clear()
        self.clock.time += timedelta(seconds=8)
        self.assertEqual(self.cycle()["accepted"], 1)
        self.assertEqual([(k, q["entity_id"]) for k, q in self.calls], [("fallback", [B])])
        clone = self.db.with_name("copy.db")
        backup(self.db, clone)
        self.assertEqual(verify_archive(clone)["runs"], 0)
        self.assertEqual(public_session(clone, self.clock(), False)["rows"][0]["basic"], x["basic"])
        self.clock.time += timedelta(seconds=55)
        self.assertNotIn("basic", self.view()["rows"][0])
        self.cycle()
        self.assertNotIn("primary", [k for k, _ in self.calls])

    def test_duplicate_wrong_venue_and_impossible_prices_do_not_enter_basis(self):
        self.table.extend([self.table[0], dict(self.table[0], 最新价=102, 涨跌额=2, 涨跌幅=2)])
        self.table[1]["昨收"] = 98
        self.table.extend([stock("BJ:stock:920001", "合成丁"), dict(self.table[2], 代码=9998)])
        del self.routes["fallback"]
        result = self.cycle()
        self.assertEqual(result["accepted"], 0)
        x, y, z = self.view()["rows"]
        self.assertFalse(x.get("basic") or y.get("basic"))
        self.assertEqual((z["name"], z["basic"]["value"]), ("合成丙", "101"))
        self.assertFalse(z["timely"] or z["formal"])

    def use_local(self, response):
        self.routes["primary"].update(format="tdx-tq-pricevol", url="http://127.0.0.1:17709/",
                                      source="tdx-tq", upstream="tdx", version="1.3.6")
        self.native = loopback_tq(self, response)

    def test_local_pricevol_uses_exact_request_and_recovers_only_missing_or_priority(self):
        def answer(request):
            rows = {k: dict(LastClose="100.00", Now="103.00", Volume="450")
                    for k in request["params"]["stock_list"] if not k.startswith(C[-6:])}
            return dict(id=request["id"], result=dict(ErrorId="0", Value=rows))

        self.use_local(answer)
        self.assertEqual(self.cycle()["basic_received"], 1)
        self.assertEqual(self.native, [
            ("/", dict(id=1, method="get_pricevol", params=dict(stock_list=["609999.SH", "009998.SZ"])))])
        self.assertEqual([q["entity_id"] for k, q in self.calls if k == "fallback"], [[B], [C]])
        view = self.view()
        self.assertEqual(view["coverage"]["timely"], 2)
        row = view["rows"][0]
        self.assertEqual((row["basic"]["value"], row["basic"]["volume_lots"]), ("103.00", "450"))
        self.assertIsNone(row["price"])
        self.assertFalse(view["formal"])
        self.clock.time += timedelta(seconds=2)
        self.cycle()
        self.assertEqual(len(self.native), 1)
        self.clock.time += timedelta(seconds=6)
        self.cycle()
        self.assertEqual(len(self.native), 1)
        self.assertEqual([q["entity_id"] for k, q in self.calls if k == "fallback"], [[B], [C], [B]])

    def test_unreported_module_is_explicit_private_pricevol_only(self):
        from tianshu.collection import _endpoint
        status = "TQ模块版本未回报"
        with patch.dict(self.routes["primary"], version=status), self.assertRaises(ValueError):
            validate(self.plan)  # AKShare still needs its installed version.
        self.use_local(lambda q: self.fail("validation cannot request prices"))
        local = self.routes["primary"]
        for wrong in ("V7.73", "7.73", "unknown", "", None, status + " "):
            with patch.dict(local, version=wrong), self.assertRaises(ValueError):
                validate(self.plan)
        del local["version"]
        with self.assertRaises(ValueError):
            validate(self.plan)
        local["version"] = status
        validate(self.plan)
        daily = dict(local, format="tdx-tq-day", batch_size=1)
        del daily["valid_seconds"]
        with self.assertRaises(ValueError):
            _endpoint(daily, set(self.plan["sources"]))
        _endpoint(dict(daily, version="1.3.6"), set(self.plan["sources"]))
        with patch.dict(local, url=self.url), self.assertRaises(ValueError):
            validate(self.plan)
        self.assertFalse(self.native)

    def test_pricevol_without_module_version_stays_untimed_and_ignores_unverified_amount(self):
        def answer(q):
            rows = {code: dict(Code=code, LastClose="100", Now="98.62", Volume=450, Zaf="-1.38",
                               Amount="987654321.21", ErrorId=0) for code in q["params"]["stock_list"]}
            return dict(id=q["id"], result=dict(ErrorId=0, Value=rows))
        self.use_local(answer)
        del self.routes["fallback"]
        self.routes["primary"]["version"] = "TQ模块版本未回报"
        job = self.cycle()
        self.assertEqual((job["basic_received"], job["accepted"], job["formal"]), (3, 0, False))
        self.assertEqual([query["method"] for _, query in self.native], ["get_pricevol"] * 2)
        view = self.view()
        self.assertEqual((view["coverage"]["untimed"], view["coverage"]["timely"]), (3, 0))
        for row in view["rows"]:
            observation = row["basic"]
            self.assertEqual(observation["version"], "TQ模块版本未回报")
            self.assertEqual((observation["value"], observation["reference"], observation["pct"],
                              observation["volume_lots"]), ("98.62", "100", "-1.38", "450"))
            self.assertFalse({"trade_date", "source_time", "amount_cny", "Amount"} & observation.keys())
            self.assertIsNone(row["price"])
            self.assertIsNone(row["source_time"])
            self.assertFalse(row["formal"] or row["timely"])
        for path in self.db.parent.rglob("*"):
            if path.is_file():
                self.assertNotIn(b"987654321.21", path.read_bytes())
        self.clock.time += timedelta(seconds=61)
        self.assertFalse(any(row.get("basic") for row in self.view()["rows"]))

    def test_pricevol_unreported_module_cannot_hide_invalid_evidence(self):
        from tianshu.collection import _tq_result
        from tianshu.quote_rows import basic_rows
        route = dict(source="tdx-tq", upstream="tdx", format="tdx-tq-pricevol",
                     version="TQ模块版本未回报", valid_seconds=60)
        stocks = self.replies["context"]["master"]["securities"]
        code = A[-6:] + ".SH"
        quote = dict(Now="99.00", LastClose="100", Volume=450, Zaf="-1.00")
        for bad in (dict(Code="609999.SZ"), dict(ErrorId=False), dict(ErrorId=1), dict(LastClose="99"),
                    dict(Volume=None), dict(Zaf="0.00"), dict(other=1), dict(Date="20000101")):
            data = {code: quote | bad}
            result = basic_rows(route, data, json.dumps(data).encode(), stocks, [A], self.clock())
            self.assertEqual((result.rows, result.rejected), ({}, 1), bad)
        for error in (False, 1, "1", None):
            with self.assertRaises(ValueError):
                _tq_result(dict(id=1, result=dict(ErrorId=error)), 1, route)
        with self.assertRaises(ValueError):
            _tq_result(dict(id=1, result=dict(ErrorId=0)), 1, dict(route, version="1.3.6"))

    def test_unmatched_rpc_incomplete_or_wrong_provider_cannot_be_used(self):
        self.use_local(lambda q: dict(id=q["id"] + 1, result={}))
        for bad in (dict(version=""), dict(url=self.url), dict(upstream="eastmoney")):
            with patch.dict(self.routes["primary"], bad), self.assertRaises(ValueError):
                validate(self.plan)
        del self.routes["fallback"]
        self.assertEqual(self.cycle()["state"], "partial")
        self.assertFalse(any(r.get("basic") or r["price"] or r["timely"] for r in self.view()["rows"]))

    def test_only_unanswered_symbols_are_recovered_and_no_wrong_day_hint_survives(self):
        self.table[0].update(日期="2020-02-04", 股票代码="000001", 市场="深交所")
        self.table[2].update(换手率=0, 量比=0)
        job = self.cycle()
        self.assertEqual((job["accepted"], job["basic_received"], job["rejected"]), (2, 2, 1))
        self.assertEqual([q["entity_id"] for k, q in self.calls if k == "fallback"], [[B], [A]])
        x, y, z = self.view()["rows"]
        self.assertFalse(x.get("basic") or y.get("basic"))
        self.assertEqual(z["basic"]["volume_ratio"], "0")
        self.assertEqual(z["basic"]["turnover_pct"], "0")
        self.clock = Clock("12:01:00")
        self.assertFalse(any(row.get("basic") for row in self.view()["rows"]))

    def test_recent_local_view_does_not_block_recovery_after_failed_replacement(self):
        self.plan["intraday"]["focus"] = []
        self.routes["primary"]["valid_seconds"] = 3600
        self.plan["intraday"]["refresh"].update(limits=dict(event=1, market=3, focus=1), batch_size=3)
        def answer(q):
            if len(self.native) > 1:
                return dict(id=q["id"], result=dict(ErrorId="1"))
            records = {k: dict(LastClose=100, Now=103, Volume=1) for k in q["params"]["stock_list"]}
            return dict(id=q["id"], result=dict(ErrorId="0", Value=records))
        self.use_local(answer)
        self.assertEqual(self.cycle()["basic_received"], 3)
        self.assertEqual(self.view()["coverage"]["untimed"], 3)
        self.clock = Clock("10:30:03")
        self.assertEqual(self.cycle()["accepted"], 3)
        self.assertEqual([q["entity_id"] for k, q in self.calls if k == "fallback"], [[A, B, C]])
        self.assertFalse(any(row.get("basic") for row in self.view()["rows"]))

    def test_tracking_priority_is_local_and_reversible_without_modifying_the_pool(self):
        from tianshu.archive import save
        from tianshu.tracking import save_tracking
        from tests.test_tracking import sample, tracking_fixture
        self.plan["intraday"]["focus"] = []
        original = sample(code=A[-6:], price=100)
        original["rows"][0]["name"] = "合成甲"
        at = datetime.fromisoformat(original["as_of"])
        save(self.db, original, at)
        change = tracking_fixture(original)
        save_tracking(self.db, change, at)
        self.cycle()
        requests = [q for k, q in self.calls if k == "fallback"]
        self.assertEqual([q["entity_id"] for q in requests], [[A]])
        self.assertFalse(set(requests[0]) & {"watch", "position", "priority", "name", "cost", "quantity"})
        row = self.view()["rows"][0]
        self.assertTrue(row["priority"] and row["timely"])
        self.assertFalse(row["focus"])
        change.update(change_id="removed", known_at=ts("10:00:00"), watch=dict(active=False, above=None, below=None))
        position = change.pop("position")
        save_tracking(self.db, change, self.clock())
        self.assertTrue(self.view()["rows"][0]["priority"])
        change.pop("watch")
        change.update(change_id="closed", known_at=ts("10:00:01"), position=dict(position, status="closed", quantity=0))
        save_tracking(self.db, change, self.clock())
        self.calls.clear()
        self.clock.time += timedelta(seconds=8)
        self.cycle()
        self.assertFalse(self.view()["rows"][0].get("priority"))
        self.assertFalse(self.calls)

    def test_function_alias_cannot_move_requests_to_another_budget(self):
        self.plan["sources"].extend(["stock_changes_em", "wrapper-moves"])
        self.routes["moves"] = dict(self.routes["fallback"], url=self.url+"moves",
                                    source="stock_changes_em", upstream="wrapper-moves", daily_limit=1)
        with self.assertRaisesRegex(ValueError, "申报上游不符"):
            validate(self.plan)
        self.routes["moves"]["upstream"] = "eastmoney"
        with self.assertRaisesRegex(ValueError, "额度"):
            validate(self.plan)

    def test_reported_percentage_retains_verified_tie_rounding(self):
        from tianshu.quote_rows import _ak_summary
        name = "合成甲"
        meta = dict(name=name, reference_close_cny=8, trade_status="active", tradable=True)
        for price, delta, pct in (("8.09", "0.09", "1.13"), ("7.91", "-0.09", "-1.13")):
            raw = dict(stock(A, name), 最新价=price, 涨跌额=delta, 涨跌幅=pct, 昨收=8, 今开=8,
                       最高="8.10", 最低="7.90", 成交额=8000)
            self.assertEqual(_ak_summary(raw, meta, A)["pct"], pct if pct.startswith("-") else "+"+pct)

    def test_broken_whole_table_is_pulled_once_even_with_three_market_batches(self):
        self.plan["intraday"]["focus"] = []
        self.plan["intraday"]["refresh"].update(batch_size=1, limits=dict(event=1, focus=1, market=3))
        self.replies["primary"] = {"wrong": "format"}
        result = self.cycle()
        self.assertEqual([k for k, _ in self.calls].count("primary"), 1)
        self.assertEqual([q["entity_id"] for k, q in self.calls if k == "fallback"], [[A], [B], [C]])
        self.assertEqual((result["state"], result["accepted"], result["basic_received"]), ("partial", 3, 0))

    def test_all_focus_timed_out_still_gets_one_hint_without_clearing_timed_backoff(self):
        self.plan["intraday"]["focus"] = [A, B, C]
        self.plan["intraday"]["refresh"].update(batch_size=3, limits=dict(event=1, focus=3, market=3))
        self.replies["fallback"] = 500
        result = self.cycle()
        self.assertEqual([k for k, _ in self.calls], ["context", "fallback", "primary"])
        self.assertEqual((result["accepted"], result["basic_received"], result["formal"]), (0, 3, False))
        view = self.view()
        self.assertEqual((view["coverage"]["untimed"], view["coverage"]["timely"]), (3, 0))
        self.assertEqual(len(view["refresh"]["backoff"]), 3)
        self.calls.clear()
        self.clock.time += timedelta(seconds=3)
        self.replies["fallback"] = self.fill
        self.assertEqual(self.cycle()["accepted"], 3)
        self.assertEqual([k for k, _ in self.calls], ["fallback"])
        self.assertEqual(self.view()["coverage"]["untimed"], 0)

    def test_daily_watch_without_a_spare_timed_slot_keeps_its_base_quote(self):
        from tests.test_rotation import analyzed_linkage, linkage_fixture
        from tianshu.archive import save
        prior = analyzed_linkage(linkage_fixture()[1], daily=True)
        save(self.db, prior, datetime.fromisoformat(prior["as_of"]))
        self.replies["context"]["master"]["securities"][A].update(
            name="合成609999", sector="甲组", reference_close_cny=11, limit_up_cny=12, limit_down_cny=10)
        self.plan["intraday"]["focus"] = [B, C]
        self.plan["intraday"]["refresh"].update(focus_seconds=30, batch_size=1)

        def answer(q):
            self.assertEqual(q["params"]["stock_list"], ["609999.SH"])
            quote = dict(LastClose=11, Now=11, Volume=100)
            return dict(id=q["id"], result=dict(ErrorId="0", Value={"609999.SH": quote}))

        self.use_local(answer)
        for basic, personal in ((1, B), (0, C)):
            result = self.cycle()
            self.assertEqual((result["accepted"], result["basic_received"]), (1, basic))
            view = self.view()
            row = view["rows"][0]
            self.assertTrue(row["sector_watch"])
            self.assertEqual(row["basic"]["value"], "11")
            self.assertFalse(row["price"] or row["formal"] or row["timely"])
            self.assertIn(A, view["last_refresh"]["waiting"])
            self.assertEqual([q["entity_id"] for k, q in self.calls if k == "fallback"], [[personal]])
            self.calls.clear()
            self.clock.time += timedelta(seconds=30)
        self.assertEqual(len(self.native), 1)

    def test_market_hint_does_not_clear_unserved_focus_from_the_queue(self):
        self.plan["intraday"]["focus"] = [A, B]
        self.plan["intraday"]["refresh"].update(batch_size=1, limits=dict(event=1, focus=1, market=1))
        first = self.cycle()
        self.assertEqual(first["waiting"], 1)
        self.assertEqual(self.view()["last_refresh"]["waiting"], [B])
        self.calls.clear()
        self.clock.time += timedelta(seconds=1)
        self.assertEqual(self.cycle()["accepted"], 1)
        self.assertEqual([(k, q["entity_id"]) for k, q in self.calls], [("fallback", [B])])

    def test_whole_table_empty_has_no_success_timer_and_backs_off_as_one_item(self):
        del self.routes["fallback"]
        self.plan["intraday"]["focus"] = []
        self.plan["intraday"]["refresh"].update(batch_size=1, limits=dict(event=0, focus=0, market=1))
        self.replies["primary"] = []
        self.assertEqual(self.cycle()["state"], "partial")
        self.clock.time += timedelta(seconds=1)
        self.assertEqual(self.cycle()["state"], "partial")
        self.assertEqual([k for k, _ in self.calls].count("primary"), 1)
        self.clock.time += timedelta(seconds=1)
        self.replies["primary"] = self.table
        self.assertEqual(self.cycle()["basic_received"], 3)
        self.assertEqual(self.view()["coverage"]["untimed"], 3)
        self.assertEqual([k for k, _ in self.calls].count("primary"), 2)

    def test_timed_focus_conflict_needs_a_newer_print_then_recovers(self):
        def inconsistent(q):
            tick, = self.fill(q)
            other = dict(tick, payload=dict(tick["payload"], price_cny_unadjusted=103))
            return [tick, other]

        self.replies["fallback"] = inconsistent
        self.assertEqual(self.cycle()["state"], "partial")
        row = self.view()["rows"][1]
        self.assertEqual((row["status"], row.get("basic"), row["price"]), ("冲突", None, None))
        self.clock.time += timedelta(seconds=8)
        self.replies["fallback"] = self.fill
        self.assertEqual(self.cycle()["accepted"], 1)
        self.assertEqual(self.view()["rows"][1]["price"], "102")
        self.assertEqual([q["entity_id"] for k, q in self.calls if k == "fallback"], [[B], [B]])


def quote_hint():
    return dict(ok=True, endpoint="quote", tier="free", tier_name="免费示例", source="multi", elapsed_ms=4100,
                data=[dict(date="2026-07-07", open="100.00", last="101.00", high="102.00", low="99",
                           volume="10", amount="101000", turnover="1.25"),
                      dict(date="2026-07-06", last="98")])


def breadth_hint():
    row = dict(上涨="14", 下跌="3", 平盘="2", 停牌="1", 涨停="4", 跌停="0", 上涨占比="70%")
    return dict(ok=True, endpoint="changedist", tier="free", tier_name="免费示例", source="multi",
                data="discard this formatting", structured=[row], tables=[[dict(row)]])


class HintTests(TestCase):
    def setUp(self):
        self.clock = Clock("10:00:01")
        self.db = Path(self.enterContext(TemporaryDirectory())) / "test.sqlite"
        self.replies, self.calls = {}, []
        url = self.enterContext(feeds(self.replies, self.calls))
        snap, permit, _ = proof_fixture()
        snap.update(focus=[B])
        snap["refresh"].update(limits=dict(event=1, focus=1, market=2), batch_size=2)
        self.plan = live_profile(url, snap, permit)
        self.plan["sources"].extend(["AShareAPI", "ashare-api", "api.ashareapi.com", "multi"])
        routes = self.routes = self.plan["routes"]
        del routes["fallback"]
        routes["quote_hint"] = dict(url=url+"v1/quote", source="AShareAPI", upstream="ashare-api",
                                    format="ashareapi-quote", daily_limit=66, min_interval_ms=31000)
        routes["breadth_hint"] = dict(routes["quote_hint"], url=url+"v1/changedist",
                                      format="ashareapi-changedist", upstream="api.ashareapi.com")
        self.replies["v1/quote"] = quote_hint()
        self.replies["v1/changedist"] = breadth_hint()
        self.replies["context"] = {k: permit[k] for k in ("calendar", "master", "market_roster")}
        self.replies["context"]["clock_samples"] = snap["clock_samples"]
        self.replies["primary"] = self.primary

    def primary(self, query):
        at = (self.clock.time - timedelta(seconds=1)).strftime("%H:%M:%S")
        ticks = []
        for e in query["entity_id"]:
            if e == B:
                continue
            tick = wire(packet(e, at, "trade", 102))
            tick["source"], tick["payload"]["upstream"] = "unit-quote", "unit-origin"
            ticks.append(tick)
        return ticks

    def tick(self, seconds=0):
        self.clock.time += timedelta(seconds=seconds)
        job = run(self.db, self.plan, clock=self.clock, once=True)["session"]
        return job, public_session(self.db, self.clock(), False)

    def direct(self, timeout=6000):
        for name in ("quote_hint", "breadth_hint"):
            route = self.routes[name]
            route["url"] = "https://api.ashareapi.com" + urlsplit(route["url"]).path
        self.plan["timeout_ms"] = timeout
        self.plan["intraday"]["tick_seconds"] = 5
        self.plan["intraday"]["refresh"]["focus_seconds"] = 5

    def test_fresh_move_gets_the_optional_gap_before_breadth_but_cannot_skip_cooldown(self):
        from tests.test_collection import endpoint
        self.routes["moves"] = endpoint(self.routes["primary"]["url"].removesuffix("primary") + "moves",
                                        "unit-quote", "unit-origin")
        move = wire(packet(A, "10:00:00", "move", "合成异动"))
        move["source"], move["payload"]["upstream"] = "unit-quote", "unit-origin"
        self.replies.update(moves=[move], primary=[])
        _, view = self.tick()
        self.assertEqual([q["code"] for k, q in self.calls if k == "v1/quote"], [["sh609999"]])
        self.assertFalse(view["rows"][0]["price"] or view["rows"][0]["timely"])
        self.tick(10)
        self.tick(22)
        self.assertEqual([k for k, _ in self.calls if k.startswith("v1/")], ["v1/quote", "v1/changedist"])

    def test_public_client_uses_only_anonymous_system_route_and_keeps_target_tls(self):
        from tianshu.collection import _public_connection
        url = urlsplit("https://api.ashareapi.com/v1/quote")
        proxies = {"https": "http://local.invalid:3128"}
        with patch("tianshu.collection.getproxies_environment", return_value=proxies), \
                patch("tianshu.collection.HTTPSConnection") as make:
            _public_connection(url, 2)
            make.assert_called_once_with("local.invalid", 3128, timeout=2)
            make.return_value.set_tunnel.assert_called_once_with("api.ashareapi.com", 443)
            make.reset_mock()
            with patch.dict(proxies, no="api.ashareapi.com"):
                _public_connection(url, 2)
                make.assert_called_once_with("api.ashareapi.com", None, timeout=2)
                make.return_value.set_tunnel.assert_not_called()
            for proxy in ("http://user@localhost:123", "http://local.invalid/path", "file:///"):
                with patch.dict(proxies, https=proxy), self.assertRaises(ValueError):
                    _public_connection(url, 2)
            with self.assertRaises(ValueError):
                _public_connection(urlsplit("https://example.invalid/v1/quote"), 2)

    def test_late_connection_never_sends_a_get_or_holds_the_caller(self):
        from tianshu.collection import _download
        release, returned = Event(), Event()
        def delayed_connect():
            release.wait(3)
            returned.set()
        with patch("tianshu.collection._public_connection") as make:
            client = make.return_value
            client.connect.side_effect = delayed_connect
            try:
                with self.assertRaises(TimeoutError):
                    _download(urlsplit("https://api.ashareapi.com/v1/changedist"), {}, .1, 4096, hint=True)
                self.assertFalse(returned.is_set())
            finally:
                release.set()
            self.assertTrue(returned.wait(1))
            client.request.assert_not_called()

    def test_hint_never_spends_work_already_reserved_for_an_announcement(self):
        from tianshu.auto_session import _hint
        from tianshu.collection import Reader
        self.direct()
        reader = Reader(self.db, self.plan, self.clock)
        now = self.clock()
        self.plan["events"] = dict(start_at="09:00", end_at="15:00", start_date=reader.day)
        with patch.object(reader, "request", return_value=(breadth_hint(), now, b"{}")) as get:
            for seconds in (0, 1):
                reader.state["jobs"]["events"] = dict(next=(now + timedelta(seconds=seconds)).isoformat())
                self.assertIsNone(_hint(reader, [], {}, tick_deadline=now+timedelta(seconds=5)))
            get.assert_not_called()
            reader.state["jobs"]["events"] = dict(next=(now + timedelta(seconds=3)).isoformat())
            _hint(reader, [], {}, tick_deadline=now+timedelta(seconds=5))
            self.assertEqual(get.call_args.kwargs["_hint_deadline"], now + timedelta(seconds=2.75))

    def test_unspent_window_preserves_quota_even_after_slow_reservation(self):
        from tianshu.collection import Reader, _download
        self.direct(800)
        def local(url, *args, **kwargs):
            self.assertEqual(url.hostname, "127.0.0.1")
            return _download(url, *args, **kwargs)
        with patch("tianshu.collection._download", local):
            self.assertEqual(self.tick()[0]["accepted"], 2)
            self.assertNotIn("ashareapi", Reader(self.db, self.plan, self.clock).state["budgets"])
            self.db = self.db.with_name("slow.sqlite")
            self.direct()
            original = Reader.save
            def delayed(instance):
                if instance.state["budgets"].get("ashareapi", {}).get("reserved"):
                    self.clock.time += timedelta(seconds=4)
                original(instance)
            with patch.object(Reader, "save", delayed):
                self.assertEqual(self.tick()[0]["accepted"], 2)
            state = Reader(self.db, self.plan, self.clock).state
            self.assertEqual(state["budgets"]["ashareapi"], {"count": 0})
            self.assertFalse(state["hint_after"])
            self.assertNotIn("hint_pending", state)

    def test_interrupted_hint_waits_for_both_cooldowns_from_recovery(self):
        from tianshu.collection import Reader, RequestPending
        reader = Reader(self.db, self.plan, self.clock)
        original = reader.save
        def interrupted():
            if not reader.state["budgets"]["ashareapi"].get("reserved"):
                raise InterruptedError()
            original()
        with patch.object(reader, "save", interrupted), self.assertRaises(InterruptedError):
            reader.request("breadth_hint", "intraday", phase="上午连续竞价")
        self.clock.time += timedelta(seconds=10)
        reader = Reader(self.db, self.plan, self.clock)
        with self.assertRaises(RequestPending):
            reader.request("quote_hint", "intraday", phase="上午连续竞价", entity_id=[B])
        self.clock.time += timedelta(seconds=31)
        reader.request("quote_hint", "intraday", phase="上午连续竞价", entity_id=[B])
        self.clock.time += timedelta(seconds=268)
        with self.assertRaises(RequestPending):
            Reader(self.db, self.plan, self.clock).request("breadth_hint", "intraday", phase="上午连续竞价")
        self.clock.time += timedelta(seconds=1)
        Reader(self.db, self.plan, self.clock).request("breadth_hint", "intraday", phase="上午连续竞价")

    def test_delayed_hold_survives_the_delivery_deadline_and_applies_to_other_hints(self):
        from tianshu.collection import Reader, RequestPending
        for status in (200, 429, 502, 503, 504):
            db = self.db.with_name(f"delayed{status}.sqlite")
            self.replies["v1/changedist"] = (status, "150", {"retry_after_s": 180, "degraded": True})
            reader = Reader(db, self.plan, self.clock)
            with patch("tianshu.collection.monotonic", side_effect=[0, 0, 6]), self.assertRaises(ConnectionRefusedError):
                reader.request("breadth_hint", "intraday", phase="上午连续竞价")
            self.clock.time += timedelta(seconds=179)
            with self.assertRaises(RequestPending) as pending:
                Reader(db, self.plan, self.clock).request("quote_hint", "intraday",
                                                           phase="上午连续竞价", entity_id=[B])
            self.assertTrue(pending.exception.limited)

    def test_hold_on_an_unreadable_success_envelope_is_still_binding(self):
        from tianshu.collection import Reader, RequestPending
        self.replies["v1/changedist"] = (200, "180", b'{"ok":')
        reader = Reader(self.db, self.plan, self.clock)
        with self.assertRaises(ConnectionRefusedError):
            reader.request("breadth_hint", "intraday", phase="上午连续竞价")
        self.clock.time += timedelta(seconds=179)
        with self.assertRaises(RequestPending) as pending:
            Reader(self.db, self.plan, self.clock).request("quote_hint", "intraday",
                                                           phase="上午连续竞价", entity_id=[B])
        self.assertTrue(pending.exception.limited)

    def test_isolated_replays_share_quota_but_never_set_quote_clocks_or_market_counts(self):
        job, view = self.tick()
        self.assertEqual(job["hint_received"], 1)
        self.assertEqual(self.calls[-1], ("v1/changedist", {}))
        market = view["distribution_hint"]
        self.assertEqual((market["up"], market["lower"], market["trade_date"]), (14, 0, None))
        self.assertNotIn("discard this formatting", json.dumps(view))
        self.assertEqual(self.tick(30)[0]["hint_received"], 0)
        job, view = self.tick(1)
        self.assertEqual(self.calls[-1], ("v1/quote", {"code": ["sz009997"]}))
        self.assertEqual((job["hint_received"], job["formal"]), (1, False))
        b = view["rows"][1]
        self.assertEqual((b["price"], b["source_time"], b["timely"], b["status"]), (None, None, False, "缺失"))
        basic = b["basic"]
        self.assertEqual((basic["volume_lots"], basic["amount_cny"], basic["turnover_pct"],
                          basic["reference"], basic["pct"]), ("10", "101000", "1.25", "100", "+1.00"))
        self.assertNotIn("origin", basic)
        self.assertEqual(view["coverage"]["market"]["received_10m"], 2)
        self.tick(35)
        self.assertEqual([k for k, _ in self.calls if k.startswith("v1/")], ["v1/changedist", "v1/quote"])
        self.clock.time += timedelta(seconds=266)
        expired = public_session(self.db, self.clock(), False)
        self.assertNotIn("distribution_hint", expired)
        self.assertNotIn("basic", expired["rows"][1])
        self.assertEqual(verify_archive(self.db)["runs"], 0)

    def test_quota_and_retry_after_apply_across_names_without_stalling_price_requests(self):
        from tianshu.collection import Reader, RequestPending
        self.replies["v1/changedist"].update(degraded=True, retry_after_s=150)
        self.assertEqual(self.tick()[0]["state"], "partial")
        self.tick(31)
        self.assertEqual([k for k, _ in self.calls if k.startswith("v1/")], ["v1/changedist"])
        self.assertGreater([k for k, _ in self.calls].count("primary"), 2)
        reader = Reader(self.db, self.plan, self.clock)
        self.assertEqual(reader.state["budgets"]["ashareapi"]["count"], 1)
        with self.assertRaises(RequestPending):
            reader.request("quote_hint", "intraday", phase="上午连续竞价", entity_id=[A])
        self.tick(120)
        self.assertEqual(self.calls[-1], ("v1/quote", {"code": ["sz009997"]}))
        reader = Reader(self.db, self.plan, self.clock)
        reader.state["budgets"]["ashareapi"]["count"] = 66
        reader.save()
        self.clock.time += timedelta(seconds=310)
        with self.assertRaises(ConnectionRefusedError):
            Reader(self.db, self.plan, self.clock).request("breadth_hint", "intraday", phase="上午连续竞价")
        self.assertEqual([k for k, _ in self.calls].count("v1/changedist"), 1)

    def test_hint_cannot_delay_a_phase_boundary_or_block_other_supported_securities(self):
        from tianshu.auto_session import _hint
        from tianshu.collection import Reader

        reader = Reader(self.db, self.plan, self.clock)
        rows = [dict(entity_id=e, status="缺失", focus=True) for e in ("SH:stock:689999", B)]
        self.assertEqual(_hint(reader, rows, {})[0], "changedist")
        self.clock.time += timedelta(seconds=31)
        self.assertEqual(_hint(reader, rows, {})[-1], B)
        self.clock.time = datetime.fromisoformat(ts("11:29:59.500"))
        self.assertIsNone(_hint(reader, rows, {}))
        self.assertEqual([name for name, _ in self.calls], ["v1/changedist", "v1/quote"])

    def test_optional_observation_is_not_started_if_it_can_overrun_lunch(self):
        self.clock.time = datetime.fromisoformat(ts("11:29:59.5"))

        def slow(query):
            self.clock.time += timedelta(milliseconds=700)
            return breadth_hint()

        self.replies["v1/changedist"] = slow
        result, _ = self.tick()
        self.assertEqual((result["state"], result["accepted"], result["hint_received"]), ("partial", 2, 0))
        self.assertFalse(any(k.startswith("v1/") for k, _ in self.calls))

    def test_429_body_extends_cooldown_across_restarts_and_distinct_hint_routes(self):
        from tianshu.collection import Reader, RequestPending
        for i, (header, delay) in enumerate(((None, 150), ("90", 150), ("180", 180))):
            db = self.db.with_name(f"hold{i}.db")
            reader = Reader(db, self.plan, self.clock)
            with patch.dict(self.replies, {"v1/changedist": (429, header, {"retry_after_s": 150})}):
                with self.assertRaises(ConnectionRefusedError):
                    reader.request("breadth_hint", "intraday", phase="上午连续竞价")
            self.clock.time += timedelta(seconds=delay-1)
            with self.assertRaises(RequestPending) as wait:
                Reader(db, self.plan, self.clock).request("quote_hint", "intraday",
                                                         phase="上午连续竞价", entity_id=[B])
            self.assertTrue(wait.exception.limited)
            self.clock.time += timedelta(seconds=1)
            Reader(db, self.plan, self.clock).request("quote_hint", "intraday", phase="上午连续竞价", entity_id=[B])
            self.assertEqual([k for k, _ in self.calls].count("v1/quote"), i+1)

    def test_gate_blocks_other_external_routes_over_budget_aggregation_and_multiple_codes(self):
        from tianshu.collection import Reader
        for invalid in (dict(url="https://api.ashareapi.com:444/v1/quote"), dict(url="https://api.ashareapi.com/v1/changedist"),
                        dict(url="https://example.com/v1/quote"), dict(url="http://127.0.0.1:17709/v1/quote"),
                        dict(daily_limit=67), dict(min_interval_ms=30999), dict(upstream="multi"),
                        dict(format="ashareapi-changedist")):
            with self.subTest(invalid=invalid), patch.dict(self.routes["quote_hint"], invalid), self.assertRaises(ValueError):
                validate(self.plan)
        self.plan["sources"].extend(["TickFlow", "api.tickflow.org"])
        for name in ("daily", "reference", "primary", "context"):
            for label in ("api.ashareapi.com", "AShareAPI", "multi", "TickFlow", "api.tickflow.org"):
                with patch.dict(self.routes[name], upstream=label), self.assertRaises(ValueError):
                    validate(self.plan)
        with patch.dict(self.routes["primary"], url="https://api.tickflow.org/v1/quotes"), self.assertRaises(ValueError):
            validate(self.plan)
        with patch.dict(self.routes["daily"], self.routes["quote_hint"], clear=True), self.assertRaises(ValueError):
            validate(self.plan)
        reader = Reader(self.db, self.plan, self.clock)
        for keys in ([A, B], ["SH:stock:000001"], [], [A]*6):
            with self.assertRaises(ValueError):
                reader.request("quote_hint", "intraday", phase="上午连续竞价", entity_id=keys)
        self.assertFalse(self.calls)

    def test_official_direct_hint_runs_automatically_only_with_spare_tick_time(self):
        from tianshu.collection import _download
        self.routes["quote_hint"]["url"] = "https://api.ashareapi.com/v1/quote"
        self.routes["breadth_hint"]["url"] = "https://api.ashareapi.com/v1/changedist"
        self.plan["timeout_ms"] = 6000
        self.plan["intraday"]["tick_seconds"] = 5
        self.plan["intraday"]["refresh"]["focus_seconds"] = 5
        direct = []

        def download(url, query, timeout, limit, **kw):
            if url.hostname != "api.ashareapi.com":
                return _download(url, query, timeout, limit, **kw)
            direct.append((url.geturl(), query, timeout))
            self.assertGreater(timeout, 2.5)
            self.assertLessEqual(timeout, 4.75)
            self.clock.time += timedelta(seconds=2.5)
            return json.dumps(breadth_hint() if url.path.endswith("changedist") else quote_hint()).encode()

        with patch("tianshu.collection._download", download):
            job, view = self.tick()
            self.assertEqual(job["hint_received"], 1)
            self.assertEqual(view["distribution_hint"]["up"], 14)
            self.assertEqual(direct[0][:2], ("https://api.ashareapi.com/v1/changedist", {}))
            job, view = self.tick(31)
            self.assertEqual(job["hint_received"], 1)
            self.assertEqual(direct[1][:2], ("https://api.ashareapi.com/v1/quote", {"code": "sz009997"}))
            self.assertFalse(view["rows"][1]["timely"])
            self.assertIsNone(view["rows"][1]["price"])
            self.assertFalse(job["formal"])
        self.assertEqual(len(direct), 2)

    def test_slow_primary_leaves_no_direct_hint_budget_and_late_hint_is_discarded(self):
        from tianshu.collection import _download
        self.routes["breadth_hint"]["url"] = "https://api.ashareapi.com/v1/changedist"
        self.routes["quote_hint"]["url"] = "https://api.ashareapi.com/v1/quote"
        self.plan["timeout_ms"] = 6000
        self.plan["intraday"]["tick_seconds"] = 5
        self.plan["intraday"]["refresh"]["focus_seconds"] = 5
        direct = []
        advance = True

        def download(url, query, timeout, limit, **kw):
            if url.hostname == "api.ashareapi.com":
                direct.append(url.path)
                self.clock.time += timedelta(seconds=timeout + .01)
                return json.dumps(breadth_hint()).encode()
            raw = _download(url, query, timeout, limit, **kw)
            if advance and url.path == "/primary":
                self.clock.time += timedelta(seconds=4)
            return raw

        with patch("tianshu.collection._download", download):
            job, view = self.tick()
            self.assertEqual(job["hint_received"], 0)
            self.assertEqual(direct, [])
            self.assertNotIn("distribution_hint", view)
            advance = False
            job, view = self.tick(31)
            self.assertEqual(direct, ["/v1/changedist"])
            self.assertEqual(job["hint_received"], 0)
            self.assertNotIn("distribution_hint", view)
            self.assertEqual(job["state"], "partial")

    def test_direct_hint_skips_short_window_and_requires_authorized_scheduler(self):
        from tianshu.auto_session import _hint
        from tianshu.collection import Reader
        self.routes["breadth_hint"]["url"] = "https://api.ashareapi.com/v1/changedist"
        self.routes["quote_hint"]["url"] = "https://api.ashareapi.com/v1/quote"
        validate(self.plan)
        with patch.dict(self.plan, local_analysis_and_archive=False), self.assertRaises(ValueError):
            validate(self.plan)
        reader = Reader(self.db, self.plan, self.clock)
        with patch("tianshu.collection._download") as downloader:
            self.assertIsNone(_hint(reader, [], {}, tick_deadline=self.clock()+timedelta(seconds=1)))
            with self.assertRaises(ValueError):
                reader.request("breadth_hint", "intraday", phase="上午连续竞价")
            downloader.assert_not_called()
        self.assertFalse(reader.state["budgets"]["ashareapi"]["count"])

    def test_an_aggregate_cannot_be_wrapped_as_a_timed_quote_or_reused_over_a_current_primary(self):
        from tianshu.session import analyze_session
        snapshot, permit, now = proof_fixture()
        for alias in ("ashareapi", "api.ashareapi.com", "multi", "TickFlow", "api.tickflow.org"):
            permit["sources"].append(alias)
            snapshot["observations"][-1]["payload"]["upstream"] = alias
            with self.subTest(alias=alias), self.assertRaises(ValueError):
                analyze_session(snapshot, permit, now)
        del self.routes["breadth_hint"]
        self.assertEqual(self.tick()[1]["rows"][1]["basic"]["value"], "101.00")
        def recover(q):
            ticks = self.primary(q)
            if B in q["entity_id"]:
                tick, = self.primary({"entity_id": [A]})
                tick["entity_id"] = tick["payload"]["entity_id"] = B
                ticks.append(tick)
            return ticks
        self.replies["primary"] = recover
        current = self.tick(8)[1]["rows"][1]
        self.assertEqual((current["price"], current["timely"]), ("102", True))
        self.assertNotIn("basic", current)
        self.assertEqual([k for k, _ in self.calls].count("v1/quote"), 1)

    def test_corrupt_or_stale_originals_and_ambiguous_counts_do_not_create_observations(self):
        from tianshu.quote_rows import read_hint
        stock = proof_fixture()[1]["master"]["securities"][B]

        def read(body):
            return read_hint(body["endpoint"], body, json.dumps(body).encode(), self.clock(), "2026-07-07",
                             entity=B, stock=stock)

        for invalid in (dict(date="2026-07-06"), dict(code="sh009997"), dict(volume="1000"), dict(last="0"),
                        dict(amount="0"), dict(low="101"), dict(turnover="-1"), dict(last=None),
                        dict(exchange="1"), dict(open="103")):
            body = quote_hint()
            body["data"][0].update(invalid)
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                read(body)
        for flags in (dict(stale=True), dict(stale_age_s=1), dict(degraded=True), dict(ok=1),
                      dict(tier="pro"), dict(tier_name=9), dict(tier_name=""), dict(date="2026-07-06"), dict(trade_date="2026-07-06"),
                      dict(retry_after_s=80)):
            for orig in (quote_hint(), breadth_hint()):
                with self.assertRaises(ValueError):
                    read(orig | flags)
        for change in (dict(上涨="--"), dict(跌停="4"), dict(涨停="15"), dict(平盘=0), dict(停牌="1.1"),
                       dict(日期="2026-07-06")):
            body = breadth_hint()
            body["structured"][0].update(change)
            body.pop("tables")
            with self.assertRaises(ValueError):
                read(body)
        body = quote_hint()
        body["data"][0]["turnover"] = "-"
        self.assertNotIn("turnover_pct", read(body))
        with self.assertRaises(ValueError):
            read(dict(body, data=body["data"]*16))
        for mismatch in (dict(上涨="11"), dict(交易日="2026-07-06"), dict(上涨占比="0%")):
            dist = breadth_hint()
            dist["tables"][0][0].update(mismatch)
            with self.assertRaises(ValueError):
                read(dist)
