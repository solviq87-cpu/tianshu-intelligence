"""Synthetic wire-format tests. All TLS connections are in-memory substitutes."""

from hashlib import sha256
from io import BytesIO
import json
import ssl
from unittest import TestCase
from unittest.mock import patch
from urllib.parse import parse_qs

from tianshu import feishu


APP = "cli_" + "A" * 16
USER = "ou_" + "B" * 32
TOKEN = "synthetic-bearer"
SECRET = "offline+only&not=a:credential"
TEXT = '离线样本「甲」\n"乙"'
MESSAGE = "om_" + "C" * 32
UNIQUE = "a" * 50


class Reply(BytesIO):
    def __init__(self, payload, status=200, **headers):
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        super().__init__(raw)
        self.status = status
        self.headers = {"Content-Length": str(len(raw)), **headers}

    def getheader(self, key):
        return self.headers.get(key)


class MemoryWire:
    def __init__(self):
        self.calls = []
        self.reply = None
        self.closed = False

    def request(self, method, path, *, body, headers):
        self.calls.append((method, path, body, headers))

    def getresponse(self):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply

    def set_debuglevel(self, value):
        self.debug = value

    def close(self):
        self.closed = True


class FeishuTests(TestCase):
    def setUp(self):
        self.wire = MemoryWire()
        socket = patch("socket.create_connection", side_effect=AssertionError("离线测试禁止连接"))
        self.socket = socket.start()
        self.addCleanup(socket.stop)
        self.addCleanup(self.socket.assert_not_called)
        for stub in (patch.object(ssl.SSLContext, "load_default_certs"),
                     patch.object(feishu, "HTTPSConnection", return_value=self.wire)):
            self.connection = stub.start()
            self.addCleanup(stub.stop)

    def check_tls(self, host):
        self.assertEqual(self.connection.call_count, 1)
        args, kwargs = self.connection.call_args
        self.assertEqual(args, (host,))
        context = kwargs["context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)
        self.assertIsNone(getattr(context, "keylog_filename", None))
        self.assertGreater(kwargs["timeout"], 0)
        self.assertTrue(self.wire.closed)
        self.assertEqual(self.wire.debug, 0)

    def test_custom_app_form_only_and_no_token_cache(self):
        success = dict(code=0, token_type="Bearer", access_token=TOKEN, expires_in=7200,
                       scope="im:message:send_as_bot")
        self.wire.reply = Reply(success)
        self.assertEqual(feishu.authenticate(APP, SECRET), TOKEN)
        self.check_tls("accounts.feishu.cn")
        method, path, body, headers = self.wire.calls[0]
        self.assertEqual((method, path), ("POST", "/oauth/v3/token"))
        self.assertEqual(headers["Content-Type"], "application/x-www-form-urlencoded")
        self.assertNotIn("Authorization", headers)
        self.assertEqual(parse_qs(body.decode()), dict(client_id=[APP], client_secret=[SECRET],
                         grant_type=["client_credentials"], scope=["im:message:send_as_bot"]))
        for error in (TimeoutError(SECRET), Reply(success, 302, Location="https://invalid.example/"),
                      Reply(success | {"code": 20002, "error_description": SECRET}),
                      Reply(success | {"token_type": "Basic"}), Reply(success | {"expires_in": True}),
                      Reply(success | {"access_token": TOKEN+"\n"}), Reply(success | {"scope": "other"}),
                      Reply(dict(code=0, tenant_access_token=TOKEN, expire=3600))):
            before = len(self.wire.calls)
            self.wire.reply = error
            with self.assertRaises(ValueError) as caught:
                feishu.authenticate(APP, SECRET)
            self.assertEqual(len(self.wire.calls), before + 1)
            self.assertIsNone(caught.exception.__context__)
            self.assertNotIn(SECRET, str(caught.exception))
            self.assertNotIn(TOKEN, str(caught.exception))

    def test_single_open_id_and_only_a_gateway_ack(self):
        self.wire.reply = Reply(dict(code=0, data=dict(message_id=MESSAGE, chat_id="oc_unpublished",
                                 msg_type="text", body={"content": TEXT}, create_time="1700000000000")))
        original = self.wire.reply.getvalue()
        result = feishu.send_text(TOKEN, USER, TEXT, UNIQUE)
        self.check_tls("open.feishu.cn")
        method, path, body, headers = self.wire.calls[0]
        self.assertEqual((method, path), ("POST", "/open-apis/im/v1/messages?receive_id_type=open_id"))
        self.assertEqual(headers["Authorization"], "Bearer " + TOKEN)
        content = json.loads(body)
        self.assertEqual(json.loads(content.pop("content")), {"text": TEXT})
        self.assertEqual(content, dict(uuid=UNIQUE, receive_id=USER, msg_type="text"))
        self.assertEqual(result, dict(operation="accepted", code=0, message_ref=sha256(MESSAGE.encode()).hexdigest(),
                                      response_digest=sha256(original).hexdigest()))

    def test_no_connection_on_invalid_destination_or_payload(self):
        feishu.validate_destination(APP, USER)
        for key, recipient in ((APP, "oc_group"), ("https://invalid.example", USER), (APP, USER+" "),
                               (APP, USER+","+USER), (APP, "ou_"), (APP, "on_union"), (APP, None)):
            with self.assertRaises(ValueError):
                feishu.validate_destination(key, recipient)
        with self.assertRaises(ValueError):
            feishu.authenticate(APP, SECRET+"\r")
        for args in ((TOKEN, "oc_group", TEXT, UNIQUE), (TOKEN+"\n", USER, TEXT, UNIQUE),
                     (TOKEN, USER, " ", UNIQUE), (TOKEN, USER, TEXT, ""), (TOKEN, USER, TEXT, UNIQUE+"b"),
                     (TOKEN, USER, "汉"*53000, UNIQUE)):
            self.assertEqual(feishu.send_text(*args), dict(operation="failed", code=None,
                                                          message_ref=None, response_digest=None))
        self.connection.assert_not_called()

    def test_unknown_outcome_never_retries_follows_redirect_or_leaks(self):
        ack = dict(code=0, data=dict(message_id=MESSAGE))
        cases = (TimeoutError(TOKEN+USER), ConnectionError(SECRET), Reply(b""), Reply(b"private-error-body"),
                 Reply(ack, 307, Location="https://invalid.example/"), Reply(ack, 502),
                 Reply({"code": 230049}), Reply({"code": False, "data": ack["data"]}),
                 Reply({"code": 0}), Reply({"code": 0, "data": {"message_id": " "}}),
                 Reply({"code": 230034, "data": ack["data"]}, 400),
                 Reply(b'{"code":42,"code":0,"data":{"message_id":"om_mock"}}'),
                 Reply(ack, **{"Content-Length": "999"}), Reply(ack, **{"Transfer-Encoding": "chunked"}),
                 Reply(ack, **{"Content-Length": "99999999"}), Reply(ack | {"error": SECRET}),
                 Reply(dict(code=0, data=dict(message_id=MESSAGE, chat_type="group"))),
                 Reply(dict(code=0, data=dict(message_id=MESSAGE, receive_id="ou_other"))))
        for i, reply in enumerate(cases, 1):
            self.wire.reply = reply
            result = feishu.send_text(TOKEN, USER, TEXT, UNIQUE)
            self.assertEqual(len(self.wire.calls), i)
            self.assertEqual(self.connection.call_count, i)
            self.assertEqual(result["operation"], "unknown")
            self.assertIsNone(result["message_ref"])
            for field in (TOKEN, USER, TEXT, SECRET, MESSAGE, "private-error-body"):
                self.assertNotIn(field, str(result))

    def test_explicit_rejection_and_no_quota_retry(self):
        for status, code in ((400, 230034), (200, 230053), (429, 99991400), (400, 99991403)):
            self.wire.reply = Reply({"code": code, "msg": SECRET}, status)
            digest = sha256(self.wire.reply.getvalue()).hexdigest()
            self.assertEqual(feishu.send_text(TOKEN, USER, TEXT, UNIQUE),
                             dict(operation="failed", code=code, message_ref=None, response_digest=digest))
        self.assertEqual(len(self.wire.calls), 4)


class PrivateDraft(TestCase):
    def test_terminal_only(self):
        from tianshu.notice_cli import _interactive_terms, _draft
        value = "TS1/2028-01-01T14:00/2/22:00-08:00/plan,closing"
        with patch("builtins.input", side_effect=["是"]*3+[value]), patch(
                "tianshu.notice_cli.read_secret", return_value="fixture"):
            terms = _interactive_terms()
        self.assertEqual(terms["topics"], ["plan","closing"])
        self.assertEqual(terms["quiet_hours"], [["22:00","08:00"]])
        self.assertEqual(terms["valid_until"], "2028-01-01T14:00:00+08:00")
        self.assertEqual(_draft("TS1/2028-01-01T14:00/2//")["topics"], [])
        with patch("builtins.input",return_value=value), self.assertRaises(ValueError):
            _interactive_terms()
        for bad in (value+"/remote",value+",plan",value+"/secret",value+",send",
                    value.replace("22:", "25:"),value.replace("/2/", "/0/")):
            with self.assertRaises(ValueError):
                _draft(bad)
