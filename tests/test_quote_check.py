"""Exercise the actual owner and Reader with local, invented quotes and no network."""

from contextlib import redirect_stdout
from datetime import datetime, timedelta
from io import StringIO
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

from tests.test_ths import fixture
from tianshu import owner, scheduler, ths_schedule, tickflow
from tianshu.collection import Reader, _download, private_read, validate
from tianshu.operations import _exclusive
from tianshu.quote_check import QuoteCheck, inspect_quote


ENTITY = "SH:stock:609999"


class QuoteCheckTests(TestCase):
    def setUp(self):
        self.db = Path(self.enterContext(TemporaryDirectory())) / "unit.sqlite"
        self.at = datetime.fromisoformat("2026-07-07T10:00:08+08:00")
        self.secret = secrets.token_hex(24)
        self.password = secrets.token_urlsafe(24)
        self.recovery = owner.initialize(self.db, self.password, self.at)
        self.args = SimpleNamespace(db=self.db, profile=None, check_quote=True, required_bytes=None)
        self.enterContext(patch("socket.create_connection", side_effect=AssertionError("offline only")))
        self.enterContext(patch("tianshu.owner_cli.now", side_effect=lambda: self.at))
        self.network = self.enterContext(patch("tianshu.collection._download"))
        self.network.side_effect = self.reply
        self.out = self.enterContext(redirect_stdout(StringIO()))
        self.receipt = self.db.parent/"runtime"/"unit.sqlite.collection"

    def reply(self, url, query, timeout, limit, **options):
        options.pop("before_send")()
        self.assertLessEqual(timeout, 5)
        if url.geturl() == ths_schedule.ENDPOINTS["primary"]:
            self.assertEqual(query, {"thscodes": "609999.SH"})
            self.assertEqual(options, dict(api_key=self.secret))
            return 200, json.dumps(fixture("snapshot", [ENTITY], self.at)).encode()
        if url.geturl() == tickflow.URL:
            self.assertEqual(query, {"symbols": "609999.SH"})
            self.assertEqual(options, dict(api_key=self.secret, hint=True))
            data = [dict(symbol="609999.SH", region="CN", last_price=101, prev_close=100, open=100,
                         low=99, high=102, amount=101000, volume=10,
                         timestamp=int(self.at.timestamp()*1000)-2000)]
            return 200, json.dumps(dict(data=data)).encode()
        self.assertEqual(url.geturl(), "http://127.0.0.1:17709/")
        self.assertEqual(options, dict(tq=("tdx-tq-pricevol", [ENTITY], 1, "2026-07-07")))
        item = dict(Now=102, LastClose=100, Volume=100, Amount="unverified", Zaf=2)
        return json.dumps(dict(id=1, result=dict(ErrorId=0, Value={"609999.SH": item}))).encode()

    def call(self, source="1", *, code="609999.SH", grant="确认", password=None, version="未回报"):
        answers = [source, code] + ([version] if source == "3" else []) + ["仅隔离验证", grant]
        hidden = [password or self.password] + ([] if source == "3" else [self.secret])
        with patch("builtins.input", side_effect=answers), patch("tianshu.owner_cli.read_secret", side_effect=hidden):
            scheduler.execute(self.args)
        return self.out.getvalue()

    def tearDown(self):
        self.assertFalse(self.db.exists())
        self.assertNotIn(self.secret, self.out.getvalue())
        self.assertNotIn(self.password, self.out.getvalue())
        for f in self.db.parent.rglob("*"):
            if f.is_file():
                self.assertNotIn(self.secret.encode(), f.read_bytes())
                self.assertNotIn(b"fictional-case", f.read_bytes())

    def test_native_financial_receipt_has_no_v0_context_or_live_trade_and_no_second_spend(self):
        view = self.call()
        self.assertIn("同花顺扶摇 609999.SH", view)
        self.assertIn("100000 股，成交额 10200000 元", view)
        self.assertIn("供应商报时", view)
        self.assertNotIn("fictional-case", view)
        self.assertNotIn(b"10200000", private_read(self.receipt))
        for source in ("1", "2"):
            with self.assertRaises(ValueError):
                self.call(source)
        self.assertEqual(self.network.call_count, 1)
        state = json.loads(private_read(self.receipt))["state"]
        self.assertEqual(state["budgets"][ths_schedule.HOST]["count"], 1)
        self.assertFalse(state["receipts"] or state["jobs"])

    def test_tickflow_reports_vendor_time_and_receipt_separately(self):
        view = self.call("2")
        self.assertIn("10 手，成交额 101000 元", view)
        self.assertIn("10:00:06", view)
        self.assertIn("10:00:08", view)
        self.assertIn("未核实交易所源时", view)
        self.network.assert_called_once()

    def test_close_checks_only_today_unadjusted_without_using_the_snapshot_or_followup(self):
        self.at = self.at.replace(hour=15, minute=30, second=0)
        def reply(url, query, timeout, limit, **options):
            options.pop("before_send")()
            self.assertEqual(options, dict(api_key=self.secret))
            self.assertEqual(url.geturl(), ths_schedule.ENDPOINTS["daily"])
            start = int(self.at.replace(hour=0, minute=0).timestamp()*1000)
            self.assertEqual(query, dict(thscodes="609999.SH", interval="1d", adjust="none",
                                         start=start, end=start+86400000-1))
            return 200, json.dumps(fixture("daily", [ENTITY], self.at, batch=True)).encode()
        self.network.side_effect = reply
        view = self.call()
        self.assertIn("2026-07-07 不复权日 K", view)
        self.assertIn("供应商报时 15:30:00", view)
        self.assertIn("适用前收和独立核价待核", view)
        self.assertNotIn(b"10200000", private_read(self.receipt))
        with self.assertRaises((ValueError, ConnectionRefusedError)):
            self.call()
        self.network.assert_called_once()

    def test_close_tq_uses_native_one_bar_and_keeps_auction_units_and_date_only(self):
        self.at = self.at.replace(hour=22)
        def reply(url, query, timeout, limit, **options):
            options.pop("before_send")()
            self.assertEqual(url.geturl(), "http://127.0.0.1:17709/")
            self.assertEqual(options, dict(tq=("tdx-tq-day", [ENTITY], 1, "2026-07-07")))
            point = dict(Date=["20260707"], Time=["0"], ErrorId="0", ForwardFactor=["1.0"],
                         Open=["10.00"], High=["11.00"], Low=["9.80"], Close=["11.00"],
                         Volume=["500000.00"], Amount=["500.00"])
            data = dict(id=1, result=dict(ErrorId="0", has_more=False, KlinePaged=True, stock_total=1,
                        KlineTotal={"609999.SH": 1}, Value={"609999.SH": point}))
            return json.dumps(data).encode()
        self.network.side_effect = reply
        with self.assertRaises(ValueError):
            self.call("3")
        view = self.call("3", version="1.3.6")
        self.assertIn("竞价 500000 股、原报 500.00 万元，不含盘后成交", view)
        self.assertIn("只有日期，缺发布时刻", view)
        self.assertNotIn("涨跌", view)
        self.assertNotIn(b"500000", private_read(self.receipt))
        self.network.assert_called_once()

    def test_daily_probe_blocks_early_or_invalid_bars_and_never_leaves_the_approved_day(self):
        self.at = self.at.replace(hour=15, minute=29, second=59)
        with self.assertRaises(ValueError):
            self.call()
        self.at += timedelta(seconds=1)
        with self.assertRaises(ValueError):
            self.call("2")
        late = self.at.replace(hour=23, minute=59, second=59)
        scope = QuoteCheck("1", ENTITY, late, "isolated", lambda _: self.secret)
        clock = [late]
        reader = Reader(self.db, scope, lambda: clock[0], lambda: True)
        clock[0] += timedelta(seconds=1)
        with self.assertRaises(ValueError):
            inspect_quote(reader, scope)
        self.network.assert_not_called()
        for case in ("wrong-day", "early", "future", "wrong-stock", "missing"):
            with self.subTest(case=case):
                doc = fixture("daily", [ENTITY], self.at, batch=True)
                group = doc["data"]["item"][0]
                if case == "wrong-day":
                    group["item"][0]["date_ms"] -= 86400000
                elif case == "wrong-stock":
                    group["thscode"] = "609998.SH"
                elif case == "missing":
                    del group["item"][0]["open_price"]
                else:
                    group["timestamp"] += 1 if case == "future" else -1
                self.network.side_effect = None
                self.network.return_value = (200, json.dumps(doc).encode())
                scope = QuoteCheck("1", ENTITY, self.at, "isolated", lambda _: self.secret)
                reader = Reader(self.db.with_name(case+".sqlite"), scope, lambda: self.at, lambda: True)
                with self.assertRaises(ValueError):
                    inspect_quote(reader, scope)
        self.assertFalse(self.receipt.exists())

    def test_keyboard_time_cannot_consume_network_budget_or_extend_approval(self):
        for seconds in (15, 121):
            with self.subTest(seconds=seconds):
                def read(_):
                    self.at += timedelta(seconds=seconds)
                    return self.secret
                scope = QuoteCheck("2", ENTITY, self.at, "isolated", read)
                db = self.db.with_name(f"unit-{seconds}.sqlite")
                reader = Reader(db, scope, lambda: self.at, lambda: True)
                if seconds == 15:
                    self.assertIn("10 手", inspect_quote(reader, scope))
                else:
                    with self.assertRaises(ValueError):
                        inspect_quote(reader, scope)
                    self.assertFalse(reader.path.exists())
        self.network.assert_called_once()

    def test_pricevol_cannot_assert_market_time_or_guess_the_amount(self):
        view = self.call("3")
        self.assertIn("100 手，成交额 单位待核", view)
        self.assertIn("缺报时", view)
        self.assertNotIn("unverified", view)
        self.network.assert_called_once()

    def test_consent_phase_lock_and_identity_are_required(self):
        with self.assertRaises(ValueError):
            self.call(grant="")
        with self.assertRaises(ValueError):
            self.call(code="609999.SZ")
        with self.assertRaises(ValueError):
            self.call(password=secrets.token_urlsafe(24))
        with _exclusive(self.db, "scheduler"), self.assertRaises(ValueError):
            self.call()
        self.at = self.at.replace(hour=12)
        with self.assertRaises(ValueError):
            self.call()
        self.network.assert_not_called()
        self.assertFalse(self.receipt.exists())

    def test_recovery_during_connect_stops_before_sending_a_key_or_rpc(self):
        # This double includes DNS/connection setup, then stops before any HTTP.
        with patch("tianshu.collection._download", _download):
            for source in ("1", "2", "3"):
                factory = "HTTPConnection" if source == "3" else "HTTPSConnection"
                valid = True
                def revoke():
                    nonlocal valid
                    valid = False
                key, version = (None, "TQ模块版本未回报") if source == "3" else (lambda _: self.secret, None)
                scope = QuoteCheck(source, ENTITY, self.at, "isolated", key, version)
                db = self.db.with_name("stopped-" + source + ".sqlite")
                reader = Reader(db, scope, lambda: self.at, lambda: valid)
                with patch("tianshu.collection." + factory) as create:
                    client = create.return_value
                    client.connect.side_effect = revoke
                    with self.assertRaises(ValueError):
                        inspect_quote(reader, scope)
                    client.connect.assert_called_once()
                    client.request.assert_not_called()
                    client.close.assert_called_once()

    def test_recovery_while_receiving_prevents_display(self):
        def recover(*args, **opts):
            answer = self.reply(*args, **opts)
            owner.recover(self.db, self.recovery, secrets.token_urlsafe(24), self.at)
            return answer
        self.network.side_effect = recover
        with self.assertRaises(ValueError):
            self.call()
        self.assertNotIn("10200000", self.out.getvalue())
        self.network.assert_called_once()

    def test_private_plan_cannot_use_the_interactive_scope_or_redirect_its_key(self):
        scope = QuoteCheck("1", ENTITY, self.at, "isolated", lambda _: self.secret)
        self.assertNotIn(self.secret, repr(scope))
        with self.assertRaises(ValueError):
            validate(scope.settings())
        with self.assertRaises(ValueError):
            Reader(self.db, scope, lambda: self.at)
        reader = Reader(self.db, scope, lambda: self.at, lambda: True)
        reader.plan["routes"]["primary"]["url"] = "https://example.invalid/"
        with self.assertRaises(ValueError):
            inspect_quote(reader, scope)
        self.network.assert_not_called()

    def test_wrong_stock_bad_volume_stale_timestamp_and_credentials_are_not_projected(self):
        for field in ("code", "amount", "old", "secret", "auth", "timeout"):
            with self.subTest(field=field):
                db = self.db.with_name(field+".sqlite")
                data = fixture("snapshot", [ENTITY], self.at)
                item = data["data"]["item"][0]
                if field == "code":
                    item["thscode"] = "609998.SH"
                elif field == "amount":
                    item["turnover"] = 1
                elif field == "old":
                    data["data"]["timestamp"] -= 60000
                elif field == "secret":
                    data["message"] = self.secret
                self.network.side_effect = TimeoutError if field == "timeout" else None
                self.network.return_value = (403 if field == "auth" else 200, json.dumps(data).encode())
                scope = QuoteCheck("1", ENTITY, self.at, "isolated", lambda _: self.secret)
                reader = Reader(db, scope, lambda: self.at, lambda: True)
                with self.assertRaises(ValueError) as caught:
                    inspect_quote(reader, scope)
                self.assertNotIn(self.secret, str(caught.exception))
                self.assertEqual(reader.state["budgets"][ths_schedule.HOST]["count"], 1)
                self.assertFalse(db.exists())
