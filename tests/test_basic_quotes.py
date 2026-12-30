"""No provider calls. All HTTP replies and instruments are fictional."""
from datetime import datetime, timedelta
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from unittest import TestCase
from unittest.mock import patch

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
            data = json.dumps(response(request)).encode()
            self.send_response(200)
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
