"""Same-origin local archive viewer. Only owner pairing and logout accept a POST."""
from datetime import datetime, timezone
from decimal import Decimal
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from math import ceil
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _exchange_close
from .access import Access
from .owner import configured
from .archive import daily_deadline, _checked_runs, _transaction
from .events import apply_events, public_events
from .tracking import public_tracking
from .outbox import public_outbox
from .review import public_reviews
from .study import public_studies
from .shadow import public_shadows
from .charts import PERIODS
from .chart_evidence import BASES, chart_series
from .rotation import rotation
from .market import overview
from .pipeline import _fingerprint
from .session_store import public_session
from .pool_archive import public_pools

STATIC = Path(__file__).parent
ASSETS = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
          "/rotation.js": ("rotation.js", "text/javascript"),
          "/market.js": ("market.js", "text/javascript"), "/market.css": ("market.css", "text/css"),
          "/session.js": ("session.js", "text/javascript"), "/pools.js": ("pools.js", "text/javascript"),
          "/shadow.js": ("shadow.js", "text/javascript"),
          "/study.js": ("study.js", "text/javascript"),
          "/review.js": ("review.js", "text/javascript"),
          "/outbox.js": ("outbox.js", "text/javascript"),
          "/tracking.js": ("tracking.js", "text/javascript"),
          "/events.js": ("events.js", "text/javascript"),
          "/workspace.js": ("workspace.js", "text/javascript"),
          "/workspace.css": ("workspace.css", "text/css"),
          "/access.js": ("access.js", "text/javascript"),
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
        if "bar" not in row and "raw_close" in quotes[entity]:
            row["bar"] = _exchange_close(quotes[entity])[1]["bar"]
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


def public_runs(db, now, demo, *, minutes=False, sector_history=False):
    public = []
    if not db.exists():
        return public
    with _transaction(db, now) as (con, _):
        runs = [r for r in _checked_runs(con) if (r["mode"] == "synthetic") == demo]
        apply_events(con, runs, now, demo)
    for run in runs:
        run.pop("authorization_ref", None)
        run.pop("session_evidence", None)
        run.pop("next_session", None)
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
        if not minutes:
            for row in run["rows"]:
                row.pop("minutes", None)
                row.pop("book", None)
                row.pop("adjustment", None)
        if not sector_history:
            run.pop("rotation_evidence", None)
        run["market_view"] = overview(run)
        public.append(run)
    return public


def handler(db, demo):
    demonstration = demo

    class Workbench(Access, BaseHTTPRequestHandler):
        demo = demonstration
        business_db = db
        cookie = None

        def log_message(self, *args):
            pass

        def reply(self, code, mime, content):
            self.send_response(code)
            self.send_header("Content-Type", mime + "; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Cache-Control", "no-store")
            if self.cookie:
                self.send_header("Set-Cookie", self.cookie)
                self.cookie = None
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            self.send_header("Content-Security-Policy",
                             "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; "
                             "object-src 'none'; form-action 'none'")
            self.end_headers()
            self.wfile.write(content)

        def send_json(self, data):
            self.reply(200, "application/json", json.dumps(data, ensure_ascii=False, allow_nan=False).encode())

        def chart(self, query, sectors=False):
            fields = parse_qs(query, keep_blank_values=True)
            expected = {"signal", "snapshot"} if sectors else {"signal", "snapshot", "period"}
            if not sectors and "basis" in fields:
                expected.add("basis")
            if fields.keys() != expected or any(len(v) != 1 for v in fields.values()):
                return self.reply(400, "text/plain", b"Invalid chart request")
            period = fields.get("period", ["day"])[0]
            basis = fields.get("basis", ["unadjusted"])[0]
            if period not in PERIODS or basis not in BASES:
                return self.reply(400, "text/plain", b"Unknown period")
            runs = public_runs(db, datetime.now(timezone.utc), demo, minutes=not sectors,
                               sector_history=sectors)
            for run in runs:
                for row in run["rows"]:
                    if (row["signal_id"], row["snapshot_id"]) == (fields["signal"][0], fields["snapshot"][0]):
                        if sectors:
                            return self.send_json(rotation(run, runs))
                        return self.send_json(chart_series(runs, run, row["entity_id"], period, basis))
            self.reply(404, "text/plain", b"Snapshot not found")

        def do_GET(self):
            try:
                if not demo and not self.acceptable_host():
                    return self.reply(403, "text/plain", b"Forbidden")
                path = urlsplit(self.path).path
                if path in ASSETS:
                    name, mime = ASSETS[path]
                    return self.reply(200, mime, (STATIC / name).read_bytes())
                if path.startswith("/api/") and not self.access(path):
                    return
                if path == "/api/runs":
                    return self.send_json(public_runs(db, datetime.now(timezone.utc), demo))
                if path == "/api/pools":
                    fields = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if fields.keys() != {"signal", "snapshot"} or any(len(v) != 1 for v in fields.values()):
                        return self.reply(400, "text/plain", b"Invalid batch")
                    return self.send_json(public_pools(db, datetime.now(timezone.utc), demo,
                                                       fields["signal"][0], fields["snapshot"][0]))
                if path == "/api/shadows":
                    return self.send_json(public_shadows(db, datetime.now(timezone.utc), demo))
                if path == "/api/studies":
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if query and (query.keys() != {"report"} or len(query["report"]) != 1):
                        return self.reply(400, "text/plain", b"Invalid report request")
                    return self.send_json(public_studies(db, datetime.now(timezone.utc), demo,
                                                        query.get("report", [None])[0]))
                if path == "/api/reviews":
                    return self.send_json(public_reviews(db, datetime.now(timezone.utc), demo))
                if path == "/api/outbox":
                    return self.send_json(public_outbox(db, datetime.now(timezone.utc), demo))
                if path == "/api/tracking":
                    return self.send_json(public_tracking(db, datetime.now(timezone.utc), demo))
                if path == "/api/events":
                    return self.send_json(public_events(db, datetime.now(timezone.utc), demo))
                if path == "/api/session":
                    return self.send_json(public_session(db, datetime.now(timezone.utc), demo))
                if path == "/api/rotation":
                    return self.chart(urlsplit(self.path).query, sectors=True)
                if path == "/api/chart":
                    return self.chart(urlsplit(self.path).query)
                return self.reply(404, "text/plain", b"Not found")
            except (ValueError, OSError, TypeError, KeyError, AttributeError, ArithmeticError, RecursionError):
                self.reply(500, "text/plain", "读取失败，请检查本地留档。".encode())

    return Workbench


def serve(db, host, port, *, demo):
    if not demo and host != "127.0.0.1":
        raise ValueError("私有工作台只允许本机访问")
    if not demo and not configured(db):
        raise ValueError("请先在本机终端为此私有库执行 owner init，新建本人身份")
    with ThreadingHTTPServer((host, port), handler(db, demo)) as server:
        print(f"日线工作台 http://{host}:{server.server_port}/", flush=True)
        server.serve_forever()
