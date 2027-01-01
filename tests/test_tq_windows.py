"""Exercise only a disposable loopback service. No installed TQ client is contacted."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from threading import Thread
from unittest import TestCase, skipUnless


ENTRY = Path(__file__).resolve().parents[1] / "tools" / "TS-TQ-Check.cmd"
LOCAL = "http://127.0.0.1:17709/"
SHELL = shutil.which("pwsh") or shutil.which("powershell.exe")
CODES = ["600000.SH", "000001.SZ"]


def command():
    raw = ENTRY.read_bytes().decode("utf-8")
    if "\n" in raw.replace("\r\n", "") or len(raw) > 7800:
        raise ValueError("Windows 入口行结束或长度异常")
    lines = raw.replace("^\r\n", "").splitlines()
    prefix = r'"%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe" -NoLogo -NoProfile -NonInteractive -Command '
    if len(lines) != 10 or not lines[4].startswith(prefix):
        raise ValueError("Windows 入口启动参数不符")
    args = lines[4][len(prefix):]
    if not re.fullmatch(r'(?:\s+"[^"%\r\n]+")+', args):
        raise ValueError("Windows 入口命令分隔不符")
    fields = re.findall(r'"([^"]+)"', args)
    if " ".join(fields).count(LOCAL) != 1:
        raise ValueError("仅允许固定本机接口")
    return fields


@contextmanager
def fictional(replies, requests):
    class Local(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            item = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, item))
            status, data = replies(item)
            payload = json.dumps(data).encode()
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/must-not-follow")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(payload)

    with ThreadingHTTPServer(("127.0.0.1", 0), Local) as server:
        thread = Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/"
        finally:
            server.shutdown()
            thread.join(3)


class TqWindowsTests(TestCase):
    def test_entry_is_visible_readonly_and_has_one_destination(self):
        line = " ".join(command())
        self.assertEqual(re.findall(r"https?://[^']+", line), [LOCAL])
        self.assertIn("$q.Proxy=$null", line)
        self.assertIn("$q.AllowAutoRedirect=$false", line)
        self.assertIn("$q.UseDefaultCredentials=$false", line)
        self.assertNotIn("ExecutionPolicy", line)
        self.assertIn("Start-Sleep -Seconds 7", line)

    def trial(self, reply, *, fast=True):
        seen = []
        with fictional(reply, seen) as local:
            self.assertNotEqual(local, LOCAL)
            args = [part.replace(LOCAL, local) for part in command()]
            if fast:
                args = [part.replace("Start-Sleep -Seconds 7", "Start-Sleep -Milliseconds 20") for part in args]
            self.assertNotIn(LOCAL, " ".join(args))
            # Use UTF-8 for this test process, independent of the host console code page.
            args.insert(0, "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;")
            process = subprocess.run([SHELL, "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", *args],
                stdin=subprocess.DEVNULL, capture_output=True, timeout=35, env=dict(os.environ,
                    POWERSHELL_TELEMETRY_OPTOUT="1", POWERSHELL_UPDATECHECK="Off"))
        text = process.stdout.decode("utf-8", "replace")
        self.assertFalse(process.stderr, process.stderr[:400])
        self.assertNotIn("DO_NOT_DISPLAY", text)
        for i, (path, item) in enumerate(seen, 1):
            self.assertEqual((path, item["id"]), ("/", i))
            self.assertIn(item["method"], ("get_version", "get_market_snapshot_batch", "get_pricevol"))
            self.assertEqual(item["params"], {} if i == 1 else dict(stock_list=CODES))
        return process.returncode, text, [q["method"] for _, q in seen]

    @skipUnless(SHELL, "PowerShell runtime unavailable")
    def test_prices_dates_stale_and_missing_do_not_substitute_for_each_other(self):
        def reply(q):
            data = (dict(name="tqcenter", version="1.3.6") if q["id"] == 1 else
                    {CODES[0]: dict(Now="12.31", LastClose="12.21", Volume="15", RefreshTime="103002"),
                     CODES[1]: dict(Now="19.90", LastClose="20.10", Date="20000101", RefreshTime="084005")})
            return 200, dict(id=q["id"], result=dict(ErrorId="0", Value=data, note="DO_NOT_DISPLAY"))
        code, text, seen = self.trial(reply)
        self.assertEqual(code, 0, text)
        self.assertEqual(seen, ["get_version"] + ["get_market_snapshot_batch"]*3)
        self.assertIn("1.3.6", text)
        self.assertIn("6/6", text)
        self.assertIn("12.31", text)
        self.assertIn("20.10", text)
        self.assertEqual(text.count("缺日期"), 3)
        self.assertEqual(text.count("非当日"), 3)

    @skipUnless(SHELL, "PowerShell runtime unavailable")
    def test_incomplete_versions_and_prices_only_show_the_verified_stock(self):
        def reply(q):
            if q["id"] == 1:
                return 404, {}
            if q["id"] == 2:
                return 200, dict(id=q["id"], error="DO_NOT_DISPLAY")
            rows = {CODES[0]: dict(Now="12.31", LastClose="11.73"),
                    CODES[1]: dict(Now="DO_NOT_DISPLAY", LastClose="19.38")}
            return 200, dict(id=q["id"], result=rows)
        code, text, seen = self.trial(reply)
        self.assertEqual(code, 0, text)
        self.assertEqual(seen, ["get_version", "get_market_snapshot_batch"] + ["get_pricevol"]*3)
        self.assertIn("3/6", text)
        self.assertEqual(text.count("缺逐股源时间"), 3)
        self.assertEqual(text.count("前收未能核实"), 3)

    @skipUnless(SHELL, "PowerShell runtime unavailable")
    def test_code_mismatch_does_not_mix_a_previous_price_into_a_new_response(self):
        def reply(q):
            if q["id"] == 1:
                return 200, dict(id=1, result={})
            rows = {CODES[0]: dict(Code=CODES[1], Now="77.91", LastClose="77.01"),
                    CODES[1]: dict(Now="10.55", LastClose="10.51")}
            return 200, dict(id=q["id"], result=dict(Value=rows))
        code, text, _ = self.trial(reply)
        self.assertEqual(code, 0, text)
        self.assertIn("3/6", text)
        self.assertNotIn("77.91", text)
        self.assertEqual(text.count("标识不符"), 3)

    @skipUnless(SHELL, "PowerShell runtime unavailable")
    def test_rejects_redirect_wrong_id_throttle_and_too_large(self):
        for response in ((302, {}), (200, dict(id=2)), (429, {}), (200, "x"*65537)):
            code, text, seen = self.trial(lambda req: response)
            self.assertEqual((code, seen), (1, ["get_version"]), text)
            self.assertIn("未完成", text)

    @skipUnless(SHELL, "PowerShell runtime unavailable")
    def test_empty_snapshot_falls_back_once_and_one_malformed_row_does_not_hide_sibling(self):
        for empty in (None, {}, {CODES[0]: {}, CODES[1]: {}}):
            def reply(q):
                data = {} if q["id"] == 1 else empty if q["id"] == 2 else {
                    CODES[0]: dict(Now=["20.01"], LastClose="19.81"),
                    CODES[1]: dict(Now="11.85", LastClose="11.71")}
                return 200, dict(id=q["id"], result=dict(ErrorId="0", Value=data))
            code, text, seen = self.trial(reply)
            self.assertEqual(code, 0, text)
            self.assertEqual(seen, ["get_version", "get_market_snapshot_batch"] + ["get_pricevol"]*3)
            self.assertEqual(text.count("11.85"), 3)
            self.assertIn("3/6", text)
