"""Same-origin, read-only view over the local archive."""
from datetime import datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from math import ceil
from pathlib import Path
from urllib.parse import urlsplit

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .archive import daily_deadline, list_runs
from .pipeline import _fingerprint

STATIC = Path(__file__).parent
ASSETS = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
          "/app.js": ("app.js", "text/javascript")}


def _source(name):
    # An old local file may have used a request URL instead of a provider name.
    if not isinstance(name, str) or not name:
        return "来源未记录"
    if not all(c.isalnum() or c in " ._-()（）·" for c in name):
        return "来源详见本机留档"
    return name


def _project_evidence(run):
    """Read only attribution and times from the same snapshot, never score it again."""
    frozen = run.pop("frozen_inputs", None)
    if not frozen:
        return
    ref, data = json.loads(frozen, parse_float=Decimal)
    market = data["market"]
    stocks = {s["entity_id"]: s for s in data["evidence"]}
    quotes = {q["entity_id"]: q for q in data["observations"]}
    if (market["trade_date"], market["batch_id"]) != (run["trade_date"], run["batch_id"]):
        raise ValueError("市场证据与留档批次不符")
    run["market_evidence"] = {"source": _source(market["source"]), "known_at": market["known_at"]}
    if "benchmark_source" in run:
        check = ref["benchmark"]
        if (check["source"], check["source_time"]) != (run["benchmark_source"], run["benchmark_time"]):
            raise ValueError("核价证据与留档记录不符")
        run["benchmark_received"] = check["received_time"]
        run["benchmark_known"] = check["known_at"]
    for row in run["rows"]:
        entity = row["entity_id"]
        stock = stocks[entity]
        if _fingerprint([quotes[entity], stock, market]) != row["snapshot_id"]:
            raise ValueError("证券证据与冻结快照不符")
        row["stock_evidence"] = {"source": _source(stock["source"]), "known_at": stock["known_at"]}
        notices = stock.get("announcements") or {}
        state, reason = {name: (status, text) for name, status, text in row["risk"]}["公告"]
        # Keep the same scope as the frozen verdict. A hard block lists only
        # the triggering notices, not every title in the private input.
        events = []
        for item in notices.get("items", []):
            title = item.get("title")
            if (state in ("block", "clear") and item.get("blocked") is (state == "block")
                    and isinstance(title, str) and title and title in reason):
                events.append({"title": title, "published_at": item["published_at"],
                               "known_at": item["known_at"]})
        row["announcement_evidence"] = {"source": _source(notices.get("source")), "events": events}


def public_runs(db, now, demo):
    public = []
    for run in list_runs(db, now):
        if (run["mode"] == "synthetic") != demo:
            continue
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
        _project_evidence(run)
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
            except (ValueError, OSError, TypeError, KeyError, AttributeError, ArithmeticError, RecursionError):
                self.reply(500, "text/plain", "读取失败，请检查本地留档。".encode())

    return Workbench


def serve(db, host, port, *, demo):
    if not demo and host != "127.0.0.1":
        raise ValueError("私有工作台只允许本机访问")
    with ThreadingHTTPServer((host, port), handler(db, demo)) as server:
        print(f"日线工作台 http://{host}:{server.server_port}/", flush=True)
        server.serve_forever()
