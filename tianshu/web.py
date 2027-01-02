"""Same-origin local archive viewer. Research preferences are separate from formal records."""
from datetime import date, datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from math import ceil
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .access import Access
from .owner import configured
from .journal import daily_deadline, _checked_runs, _transaction, _utc
from .events import apply_events, public_events
from .tracking import public_tracking
from .notice_binding import notice_revision
from .outbox import apply_delivery, public_outbox
from .review import apply_linkage, public_reviews, review_window
from .study import public_studies
from .shadow import public_shadows
from .charts import PERIODS
from .chart_evidence import BASES
from .market import overview
from .facts import _fingerprint
from .evidence import project_evidence
from .session_store import session_scope, session_reader
from .pool_archive import public_pools
from .maintenance import refresh_status, status
from .operations import service, capacity, _read, _exists

STATIC = Path(__file__).parent
ASSETS = {"/": ("index.html", "text/html"), "/app.css": ("app.css", "text/css"),
          "/rotation.js": ("rotation.js", "text/javascript"),
          "/market.js": ("market.js", "text/javascript"), "/market.css": ("market.css", "text/css"),
          "/session.js": ("session.js", "text/javascript"), "/pools.js": ("pools.js", "text/javascript"),
          "/shadow.js": ("shadow.js", "text/javascript"),
          "/study.js": ("study.js", "text/javascript"),
          "/history-market.js": ("history-market.js", "text/javascript"),
          "/history-workspace.js": ("history-workspace.js", "text/javascript"),
          "/review.js": ("review.js", "text/javascript"),
          "/outbox.js": ("outbox.js", "text/javascript"),
          "/tracking.js": ("tracking.js", "text/javascript"),
          "/events.js": ("events.js", "text/javascript"),
          "/workspace.js": ("workspace.js", "text/javascript"),
          "/workspace.css": ("workspace.css", "text/css"),
          "/access.js": ("access.js", "text/javascript"),
          "/operations.js": ("operations.js", "text/javascript"),
          "/card-tools.js": ("card-tools.js", "text/javascript"),
          "/app.js": ("app.js", "text/javascript")}


def _batch_ref(mode, day, batch, stamp):
    return _fingerprint([mode, day, batch, _utc(stamp)])


def _heads(db, now):
    """Read committed business cursors and the owner-side notification cursor."""
    heads = dict(close=None, event=None, tape=None)
    if not db.exists() or db.stat().st_size == 0:
        return heads
    instant = _utc(now)
    notices = []
    with _read(db) as con:
        latest = con.execute("""SELECT mode,trade_date,batch_id,as_of FROM runs
            WHERE mode='historical' OR (mode='daily' AND as_of<=?)
            ORDER BY as_of DESC,id DESC LIMIT 1""", (instant,)).fetchone()
        if latest:
            heads["close"] = _batch_ref(*latest)
        if _exists(con, "news_events"):
            event = con.execute("""SELECT rowid,digest FROM news_events
                WHERE mode!='synthetic' AND imported_at<=? ORDER BY rowid DESC LIMIT 1""",
                                (instant,)).fetchone()
            if event:
                heads["event"] = _fingerprint(list(event))
        if _exists(con, "tracking_changes"):
            change = con.execute("""SELECT rowid,digest FROM tracking_changes
                WHERE mode!='synthetic' AND recorded_at<=? ORDER BY rowid DESC LIMIT 1""",
                                 (instant,)).fetchone()
            if change:
                heads["tracking"] = _fingerprint(list(change))
        if _exists(con, "study_reports"):
            report = con.execute("""SELECT id FROM study_reports WHERE recorded_at<=?
                                  ORDER BY recorded_at DESC,rowid DESC LIMIT 1""", (instant,)).fetchone()
            if report:
                heads["study"] = _fingerprint(report[0])
        if _exists(con, "shadow_events"):
            shadow = con.execute("""SELECT seq,digest FROM shadow_events WHERE at<=?
                                  ORDER BY seq DESC LIMIT 1""", (instant,)).fetchone()
            if shadow:
                heads["shadow"] = _fingerprint(list(shadow))
        if _exists(con, "notice_status"):
            # Only approved notices have a status. State can change without
            # any new capture, and several updates may share one timestamp.
            base = """SELECT d.event,e.digest,d.state,d.updated
                FROM notice_status d JOIN notice_events e ON e.id=d.event"""
            visible = """ WHERE r.mode='daily' AND r.as_of<=e.known_at
                AND e.known_at<=d.updated AND d.updated<=:at"""
            query = base + """ JOIN signals s ON s.id=e.signal AND s.mode='daily'
                JOIN runs r ON r.id=s.run_id AND r.trade_date=s.trade_date""" + visible
            if _exists(con, "notice_topics"):
                query += " UNION ALL " + base + """ JOIN notice_topics t ON t.event=e.id AND e.signal IS NULL
                    JOIN runs r ON r.id=t.run_id AND r.trade_date=t.trade_date""" + visible
            notices = con.execute(query + " ORDER BY 1", {"at": instant}).fetchall()
        if _exists(con, "captures"):
            tape = con.execute("""SELECT rowid,digest FROM captures
                WHERE mode!='synthetic' AND as_of<=? ORDER BY rowid DESC LIMIT 1""",
                               (instant,)).fetchone()
            if tape:
                heads["tape"] = _fingerprint([*tape, now.astimezone(CHINA).date().isoformat()])
    # Release the business reader before consulting the independent owner
    # store. The paired client sees only a change token, never a recipient,
    # binding revision, receipt, or dispatch authority.
    revision = notice_revision(db, now)
    if notices or revision:
        heads["notice"] = _fingerprint([revision, notices])
    return heads


def _catalogue(con, demo, now, focus):
    """Unopened dates are navigation choices only, never a status or a count."""
    index = []
    active = None
    if con.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("留档存在未关联的信号或待审记录")
    for key, mode, day, batch, stamp in con.execute(
            """SELECT id,mode,trade_date,batch_id,as_of FROM runs
               WHERE (mode='synthetic')=? ORDER BY as_of DESC, id DESC""", (demo,)):
        if (mode not in {"synthetic", "daily", "historical"} or _utc(parse_timestamp(stamp)) != stamp
                or date.fromisoformat(day).isoformat() != day):
            raise ValueError("批次日期索引不符")
        if mode == "daily" and parse_timestamp(stamp) > now:
            continue
        ticket = _batch_ref(mode, day, batch, stamp)
        if focus == ticket or not index and focus == "latest":
            active = key, len(index)
        index.append(dict(mode=mode, trade_date=day, as_of=stamp, batch_ref=ticket, catalog_only=True))
    if not active and (index or focus != "latest"):
        raise ValueError("选中的留档不存在，请刷新批次清单")
    return index, active


def public_runs(db, now, demo, *, minutes=False, sector_history=False, focus=None):
    public = []
    if not db.exists():
        return public
    notice_deadlines = {}
    with _transaction(db, now, notice_deadlines=notice_deadlines) as (con, _):
        if focus is not None:
            index, active = _catalogue(con, demo, now, focus)
            if active is None:
                return []
            runs = list(_checked_runs(con, active[0]))
        else:
            runs = [r for r in _checked_runs(con) if (r["mode"] == "synthetic") == demo]
        apply_events(con, runs, now, demo)
        apply_linkage(con, runs, active[0] if focus is not None else None)
        if not demo:
            apply_delivery(con, runs, now, db)
    for run in runs:
        run.pop("authorization_ref", None)
        licensed = run.pop("authorization_until", None)
        run.pop("session_evidence", None)
        run["session_scope"] = session_scope(run)
        run["batch_ref"] = _batch_ref(run["mode"], run["trade_date"], run["batch_id"], run["as_of"])
        run.pop("next_session", None)
        end = parse_timestamp(run["expires_at"])
        if run["mode"] == "daily":
            # A restored database or clock rollback must not expose a future
            # decision as pending. Keep the original archive untouched.
            if now < parse_timestamp(run["as_of"]):
                continue
            end = daily_deadline(run["trade_date"], end)
            for row in run["rows"]:
                if row.get("risk_stop"):
                    if row["status"] != "blocked":
                        row.setdefault("original_status", row["status"])
                        row["status"] = "blocked"
                    if row["notification"] in ("待审核", "已入队", "等待复核", "暂停待核"):
                        row["notification"] = "风险拦截"
            if not licensed:
                # Legacy decisions are still readable. Their original permits
                # did not record an enforceable deadline for a live action.
                end = min(end, now)
                for row in run["rows"]:
                    if row["notification"] in ("待审核", "已入队"):
                        row["notification"] = "许可期限待核"
        run["expired"] = (end <= now or now.astimezone(CHINA).date().isoformat() != run["trade_date"]
                          or any(row["notification"] == "已过期" for row in run["rows"]))
        if run["mode"] == "daily" and not run["expired"]:
            refresh = end
            if notice_deadlines:
                for row in run["rows"]:
                    refresh = min(refresh, notice_deadlines.get(row["signal_id"], end))
            run["refresh_after_ms"] = ceil((refresh - now).total_seconds() * 1000)
        project_evidence(run)
        if not minutes:
            for row in run["rows"]:
                row.pop("minutes", None)
                row.pop("book", None)
                row.pop("adjustment", None)
        if not sector_history:
            run.pop("rotation_evidence", None)
        run["market_view"] = overview(run)
        public.append(run)
    if focus is not None:
        selected, = public
        entry = index[active[1]]
        index[active[1]] = selected | {"batch_ref": entry["batch_ref"]}
        return index
    return public


def handler(db, demo, required_bytes=None, *, research=None, historical_market=None, windows=None, library=None):
    demonstration = demo
    read_session = session_reader(db, demo, lambda: datetime.now(timezone.utc))

    class Workbench(Access, BaseHTTPRequestHandler):
        demo = demonstration
        business_db = db
        cookie = None

        def research_watch(self, change=None):
            from .research_watch import preferences
            if demo:
                return self.reply(404, "text/plain", b"Not found")
            if change:
                available = library.read()[1] if library else historical_market
                code, selected = change["code"], change["selected"]
                if (not isinstance(code, str) or type(selected) is not bool or
                        (selected and not any(r["code"] == code for r in (available or {}).get("rows", [])))):
                    return self.reply(400, "text/plain", b"Invalid preference")
                change = (code, selected)
            try:
                codes = preferences(db, change)
            except (OSError, ValueError, RecursionError):
                return self.reply(503, "text/plain", b"Preferences unavailable")
            return self.send_json(dict(codes=codes, editable=not getattr(self.server, "phone_authority", None)))

        def history_view(self, path, research, historical_market, windows):
            if path == "/api/history-market":
                return self.send_json(None if demo else historical_market)
            query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            if query:
                if (demo or not windows or not research or research.get("error")
                        or query.keys() != {"code"} or len(query["code"]) != 1 or query["code"][0] not in windows):
                    return self.reply(404, "text/plain", b"Window unavailable")
                from .history_local import detail
                data = detail(windows[query["code"][0]], historical_market, research)
                return self.send_json(dict(data, generation=historical_market.get("generation")))
            return self.send_json(None if demo else research)

        def archive_heads(self):
            return _heads(db, datetime.now(timezone.utc))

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
            try:
                self.end_headers()
                self.wfile.write(content)
            except (ConnectionError, TimeoutError):
                # A navigation or tab close can cancel the response mid-write.
                # Never attempt a second HTTP response on that connection.
                self.close_connection = True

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
            from .chart_reader import read_chart
            result = read_chart(db, datetime.now(timezone.utc), demo, fields["signal"][0], fields["snapshot"][0],
                                period=period, basis=basis, sectors=sectors)
            if result is None:
                return self.reply(404, "text/plain", b"Snapshot not found")
            self.send_json(result)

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
                if path == "/api/notice-binding" and not demo:
                    from .notice_binding import public_binding
                    return self.send_json(public_binding(db,datetime.now(timezone.utc)))
                if path == "/api/local-observation" and not demo:
                    from .local_observation import health
                    return self.send_json(health(db))
                if path == "/api/operations" and urlsplit(self.path).query == "view=schedule":
                    return self.send_json(refresh_status(db, datetime.now(timezone.utc), demo))
                if path == "/api/operations":
                    return self.send_json(status(db, datetime.now(timezone.utc), demo, required_bytes))
                if path == "/api/runs":
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if query and (query.keys() != {"focus"} or len(query["focus"]) != 1):
                        return self.reply(400, "text/plain", b"Invalid date selection")
                    focus = query.get("focus", [None])[0]
                    if focus not in (None, "latest") and (len(focus) != 64 or
                            any(c not in "0123456789abcdef" for c in focus)):
                        return self.reply(400, "text/plain", b"Invalid date selection")
                    return self.send_json(public_runs(db, datetime.now(timezone.utc), demo, focus=focus))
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
                if path == "/api/research-watch":
                    return self.research_watch()
                if path == "/api/relay-history" and library and not demo and library.journal:
                    from .relay_journal import detail
                    q = parse_qs(urlsplit(self.path).query,keep_blank_values=True)
                    market=library.read()[1]
                    if (not market.get("relay_days") or set(q)!={"day","query","start"}
                            or any(len(v)!=1 for v in q.values()) or not q["start"][0].isdecimal()):
                        return self.reply(400,"text/plain",b"Invalid relay request")
                    try:
                        result = detail(library.journal,q["day"][0],q["query"][0],int(q["start"][0]),market["day"])
                        return self.send_json(dict(result,generation=market["generation"]))
                    except (ValueError,KeyError,OSError):
                        return self.reply(400,"text/plain",b"Invalid relay archive")
                if path == "/api/history-cycle" and library and not demo:
                    from .market_cycle import members
                    sample, market, bars = library.read()
                    q = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if (not {"day","group","query","start"} <= q.keys() <= {"day","group","query","start","order","where"} or any(len(v)!=1 for v in q.values())
                            or not market.get("cycle") or not q["start"][0].isdecimal()):
                        return self.reply(400, "text/plain", b"Invalid cycle")
                    try:
                        if q["group"][0].startswith("topic/"):
                            from .history_topics import details
                            return self.send_json(details(market,bars,q["day"][0],q["group"][0][6:],
                                                          q["query"][0],int(q["start"][0]),
                                                          q.get("order",["梯队优先"])[0],q.get("where",["全部"])[0]))
                        return self.send_json(members(market, sample, bars, q["day"][0], q["group"][0],
                                                      q["query"][0], int(q["start"][0])))
                    except ValueError:
                        return self.reply(400, "text/plain", b"Invalid cycle")
                if path in ("/api/history-market", "/api/history-research"):
                    return self.history_view(path, *(library.read() if library else (research, historical_market, windows)))
                if path == "/api/reviews":
                    query = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if query.keys() == {"batch"} and len(query["batch"]) == 1:
                        selection = json.loads(query["batch"][0])
                        if selection is not None and not (isinstance(selection, list) and len(selection) == 3
                                                          and all(isinstance(v, str) for v in selection)):
                            return self.reply(400, "text/plain", b"Invalid review selection")
                        results = review_window(db, datetime.now(timezone.utc), demo, selection)
                        for result in results:
                            if "rows" in result:
                                result["batch_ref"] = _batch_ref(result["mode"], result["trade_date"],
                                                                 result["batch_id"], result["as_of"])
                        return self.send_json(results)
                    if query:
                        return self.reply(400, "text/plain", b"Invalid review query")
                    return self.send_json(public_reviews(db, datetime.now(timezone.utc), demo))
                if path == "/api/outbox":
                    return self.send_json(public_outbox(db, datetime.now(timezone.utc), demo))
                if path == "/api/tracking":
                    return self.send_json(public_tracking(db, datetime.now(timezone.utc), demo))
                if path == "/api/market-news" and not demo:
                    from .market_news import public_briefs
                    return self.send_json(public_briefs(db, datetime.now(timezone.utc)))
                if path == "/api/events":
                    return self.send_json(public_events(db, datetime.now(timezone.utc), demo))
                if path == "/api/session":
                    fields = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
                    if not fields:
                        return self.send_json(read_session())
                    if fields.keys() != {"signal", "snapshot"} or any(len(v) != 1 for v in fields.values()):
                        return self.reply(400, "text/plain", b"Invalid price reference")
                    from .price_progress import read_progress
                    result = read_progress(db, datetime.now(timezone.utc), demo,
                                           fields["signal"][0], fields["snapshot"][0])
                    if not result:
                        return self.reply(404, "text/plain", b"Snapshot not found")
                    return self.send_json(result)
                if path == "/api/rotation":
                    return self.chart(urlsplit(self.path).query, sectors=True)
                if path == "/api/chart":
                    return self.chart(urlsplit(self.path).query)
                return self.reply(404, "text/plain", b"Not found")
            except (ValueError, OSError, TypeError, KeyError, AttributeError, ArithmeticError, RecursionError):
                self.reply(500, "text/plain", "读取失败，请检查本地留档。".encode())

    return Workbench


def shared_library(db, research_spec):
    if research_spec is None:
        return None
    from .relay_journal import archive_path
    from .history_library import Library
    from .history_topics import directory
    topics = directory(db)
    return Library(research_spec, lambda path, old: _load_history(path, old, topics), topics, archive_path(db))


def serve(db, host, port, *, demo, required_bytes=None, research_spec=None):
    if not demo and host != "127.0.0.1":
        raise ValueError("私有工作台只允许本机访问")
    if not demo and not configured(db):
        raise ValueError("请先在本机终端为此私有库执行 owner init，新建本人身份")
    if required_bytes is not None:
        capacity(db, required_bytes)
    from .relay_journal import refresh
    library = None if demo else shared_library(db, research_spec)
    view = handler(db, demo, required_bytes, library=library)
    with service(db), ThreadingHTTPServer((host, port), view) as server, refresh(library):
        if library is not None:
            library.read()
        print(f"日线工作台 http://{host}:{server.server_port}/", flush=True)
        server.serve_forever()


def _load_history(research_spec, reuse=None, topics=None):
    from .history_topics import Windows
    windows = Windows()
    research = historical_market = None
    if research_spec is not None:
        from .history_research import projection
        from .collection_state import decode, private_read
        from .history_market import market_config, snapshot
        errors = (ValueError, OSError, KeyError, IndexError, TypeError, ArithmeticError, AttributeError)
        config = None
        try:
            config = decode(private_read(research_spec))
            if config.get("market_receipts"):
                historical_market = snapshot(config["market_receipts"])
                from .history_local import enrich
                enrich(historical_market, config["market_receipts"], windows, reuse=reuse)
        except errors:
            historical_market = {"error": True}
        try:
            research = projection(research_spec, market=historical_market)
        except errors:
            research = {"error": True}
            print("历史研究清单或原件未通过核对，其他工作台功能仍可用。", flush=True)
        if historical_market and windows:
            try:
                from .market_mood import history
                historical_market["mood"] = history(historical_market, research or {}, windows)
            except errors + (StopIteration,):
                historical_market["mood"] = None
        if historical_market and config and config.get("market_receipts", {}).get("scan"):
            try:
                from .history_scan import attach
                attach(historical_market, research, config["market_receipts"]["scan"], windows)
            except errors + (StopIteration,):
                historical_market["scan_error"] = True
        if historical_market and (windows or research):
            try:
                from .history_scan import attach_legacy_conditions
                attach_legacy_conditions(historical_market, research or {}, windows)
            except errors:
                historical_market["legacy_error"] = True
        if historical_market and historical_market.get("mood"):
            try:
                from .market_cycle import historical
                historical_market["cycle"] = historical(historical_market, research or {}, windows)
            except errors + (StopIteration,):
                historical_market["cycle_error"] = True
            if topics and topics.exists() and historical_market.get("cycle"):
                try:
                    from .history_topics import attach as attach_topics, read
                    attach_topics(historical_market, research or {}, windows, read(topics))
                except errors + (StopIteration,):
                    historical_market["topics_error"] = True
            try:
                from .market_mood import recap
                recap(historical_market, research or {}, windows)
            except errors + (StopIteration,):
                historical_market["recap_error"] = True
        try:
            if historical_market is None and config and config.get("market_pages"):
                legacy = market_config(config, research)
                if legacy:
                    historical_market = snapshot(legacy)
            if historical_market and not historical_market.get("error"):
                try:
                    from .boll_history import read as read_boll
                    historical_market["boll"] = read_boll(Path(research_spec),historical_market["day"])
                except FileNotFoundError:
                    pass
                except errors:
                    historical_market["boll_error"] = True
            if historical_market:
                historical_market = json.loads(json.dumps(historical_market, default=str, allow_nan=False))
        except errors:
            historical_market = {"error": True}
        if historical_market and historical_market.get("error"):
            print("历史市场回执未通过核对，其余研究和正式记录仍可用。", flush=True)
    return research, historical_market, windows
