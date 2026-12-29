"""Same-origin, read-only view over the local archive."""
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from math import ceil
from pathlib import Path
from urllib.parse import urlsplit

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .archive import daily_deadline, list_runs

STATIC = Path(__file__).parent
ASSETS = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
          "/app.js": ("app.js", "text/javascript")}


def public_runs(db, now, demo):
    public = []
    for run in list_runs(db, now):
        if (run["mode"] == "synthetic") != demo:
            continue
        run.pop("frozen_inputs", None)
        run.pop("authorization_ref", None)
        run.pop("session_evidence", None)
        end = parse_timestamp(run["expires_at"])
        if run["mode"] == "daily":
            # A restored database or clock rollback must not expose a future
            # decision as pending. Keep the original archive untouched.
            if now < parse_timestamp(run["as_of"]):
                continue
            end = daily_deadline(run["trade_date"], end)
        run["expired"] = (end <= now or now.astimezone(CHINA).date().isoformat() != run["trade_date"]
                          or any(row["notification"] == "已过期" for row in run["rows"]))
        if run["mode"] == "daily" and not run["expired"]:
            run["refresh_after_ms"] = ceil((end - now).total_seconds() * 1000)
        public.append(run)
    return public


def handler(db, demo):
    class Workbench(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, mime, content):
            self.send_response(code)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                             "object-src 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(content)

        def do_GET(self):
            try:
                if not demo:
                    host = self.headers.get("Host", "")
                    allowed = {f"{h}:{self.server.server_port}" for h in ("localhost", "127.0.0.1")}
                    if host not in allowed or self.headers.get("Sec-Fetch-Site") == "cross-site":
                        return self.reply(403, "text/plain", b"Forbidden")
                path = urlsplit(self.path).path
                if path in ASSETS:
                    name, mime = ASSETS[path]
                    return self.reply(200, mime, (STATIC / name).read_bytes())
                if path == "/api/runs":
                    rows = public_runs(db, datetime.now(timezone.utc), demo)
                    return self.reply(200, "application/json",
                                      json.dumps(rows, ensure_ascii=False, allow_nan=False).encode())
                return self.reply(404, "text/plain", b"Not found")
            except (ValueError, OSError, TypeError, KeyError):
                self.reply(500, "text/plain", "读取失败，请检查本地留档。".encode())

    return Workbench


def serve(db, host, port, *, demo):
    if not demo and host != "127.0.0.1":
        raise ValueError("私有工作台只允许本机访问")
    with ThreadingHTTPServer((host, port), handler(db, demo)) as server:
        print(f"日线工作台 http://{host}:{server.server_port}/", flush=True)
        server.serve_forever()
