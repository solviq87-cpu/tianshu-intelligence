"""Single local coordinator. The workbench and rule modules never fetch a feed."""
from contextlib import nullcontext
from datetime import datetime, time, timedelta, timezone
from hashlib import sha256
import json
from pathlib import Path
from threading import Event

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, normalized_id
from .facts import _check, _scheduled_closure, _utc, traded_scope
from . import background, owner, owner_cli
from .auto_close import EvidenceConflict, _window, auto_close
from .pipeline import _evidence_sources
from .auto_events import collect_events, next_events
from .auto_session import collect_session, next_tick
from .auto_study import collect_study
from .session import market_phase
from .collection import Reader, RequestPending, decode, private_read, validate
from .operations import _exclusive, capacity

_INVALID = (KeyError, TypeError, ValueError, AttributeError, OverflowError, ArithmeticError, RecursionError)


def _rights(reader, mode):
    plan = reader.plan
    return dict(mode=mode, trade_date=reader.day, batch_id=plan["batch_id"], sources=plan["sources"],
                evidence_ref=plan["evidence_ref"], local_analysis_and_archive=plan["local_analysis_and_archive"],
                valid_until=plan["valid_until"])


def _context(reader, data, received):
    cal = data["calendar"]
    route = reader.plan["routes"]["context"]
    _check(cal["trade_date"] == reader.day and cal["source"] == route["source"]
           and parse_timestamp(cal["known_at"]) <= received and type(cal["is_open"]) is bool,
           "交易日历来源或日期不符")
    if cal["is_open"]:
        master = data["master"]
        _check(master["source"] in reader.plan["sources"] and master["trade_date"] == reader.day
               and parse_timestamp(master["known_at"]) <= received and master["securities"],
               "当日名册来源、时刻或证券范围不符")
    return data


def collect_close(reader, db, required_bytes):
    reader.close_stage = "context"
    plan = reader.plan
    routes = plan["routes"]

    closing = {}

    def context(data, at):
        _context(reader, data, at)
        if "closing" in data:
            _check("closing_at" in plan and data["calendar"]["is_open"] and isinstance(data["closing"], dict),
                   "收盘封板未获准或无有效原件")
            closing.update(packet=data.pop("closing"), received=at, upstream=routes["context"]["upstream"])
        _check(data.keys() == ({"calendar", "master"} if data["calendar"]["is_open"] else {"calendar"}),
               "收盘日历或名册字段异常")
        if data["calendar"]["is_open"]:
            _window(_rights(reader, "daily") | data, at)
        return data

    metadata = reader.once("context", context)
    if not metadata["calendar"]["is_open"]:
        return dict(state="closed")
    now = reader.checked_time().astimezone(CHINA)
    due = datetime.combine(now.date(), time.fromisoformat(plan["daily_at"]), CHINA)
    # The closing print remains at 15:00. Wait for the actual final volume
    # window before freezing a raw day bar or independent exchange table.
    raw_close = any("format" in routes.get(k, {}) for k in
                    ("daily", "daily_fallback", "reference", "reference_fallback"))
    if reader.day >= "2026-07-06" and (raw_close or "daily_inputs" in routes and "financial_api" in plan):
        due = max(due, datetime.combine(now.date(), time(15, 30), CHINA))
    if now < due:
        return dict(state="waiting", next=_utc(due))
    permit = _rights(reader, "daily") | metadata
    # Both price legs must cover the same predeclared trading subset. Keep
    # the full point-in-time master intact for authorization and replay.
    traded = traded_scope(permit["master"])
    if closing:
        closing["permit"] = permit
    quote = {}

    def suppliers(kind, proof):
        # An unfinished document must not become the immutable first receipt.
        # Source selection remains pinned by Reader, even across a restart.
        normalized_id(proof["evidence_ref"])
        if "origins" not in proof:
            return
        approved = {(routes[k]["source"], routes[k]["upstream"])
                    for k in (kind, kind+"_fallback") if "format" in routes.get(k, {})}
        origins = proof["origins"]
        _check(isinstance(origins, dict) and origins.keys() == traded.keys() and len(approved) == 2
               and all(normalized_id(v["evidence_ref"]) for v in origins.values())
               and {(v["source"], v["upstream"]) for v in origins.values()} == approved,
               "逐股收盘来路必须逐一绑定获准的原表路由")

    def quotes(data, at, route):
        if "financial_api" in plan and route is routes["daily"] and "daily" in reader.state["receipts"]:
            from .ths_schedule import check_cached_quote
            check_cached_quote(reader, traded, data["snapshot"])
        snapshot = data["snapshot"]
        origin = data["quote_origin"]
        suppliers("daily", origin)
        normalized_id(snapshot["calendar_source"])
        normalized_id(snapshot["master_source"])
        normalized_id(snapshot["market"]["source"])
        for row in snapshot["observations"]:
            # A stale quote can carry both prices but is not a final receipt.
            _check(row["quality"] == "available", "日线行情尚不可用或已过期")
            if "raw_close" not in row:
                # The exchange original has a separate, native time/price contract.
                parse_timestamp(row["source_time"])
                _check(row["payload"]["close_cny_unadjusted"] is not None
                       and row["payload"]["reference_close_cny"] is not None,
                       "日线收盘或适用前收尚未齐备")
        _check(data.keys() == {"snapshot", "quote_origin"}
               and origin["upstream"] == route["upstream"]
               and snapshot["mode"] == "daily" and at < parse_timestamp(snapshot["expires_at"])
               and snapshot["market"]["trade_date"] == reader.day
               and snapshot["market"]["batch_id"] == plan["batch_id"]
               and parse_timestamp(snapshot["market"]["known_at"]) <= at
               and all(parse_timestamp(row["known_at"]) <= at for row in snapshot["evidence"])
               and len(snapshot["evidence"]) == len(snapshot["observations"]) == len(traded)
               and {s["entity_id"] for s in snapshot["evidence"]} == traded.keys()
               and {s["entity_id"] for s in snapshot["observations"]} == traded.keys()
               and all(p["source"] == origin.get("origins", {}).get(p["entity_id"], route)["source"]
                   and parse_timestamp(p["received_time"]) <= at for p in snapshot["observations"]),
               "日线原件与本次请求不符")
        _check(_evidence_sources(snapshot) <= set(plan["sources"]),
               "日线证据来源或上游未获本批留档授权")
        quote.update(source=route["source"], quote_origin=origin)
        return snapshot

    def benchmark(data, at, route):
        proof = data["benchmark"]
        suppliers("reference", proof)
        # Check presence here. A complete but contradictory clock or price
        # still goes through the ordinary conflict check on frozen evidence.
        normalized_id(proof["batch_id"])
        parse_timestamp(proof["source_time"])
        parse_timestamp(proof["known_at"])
        _check(data.keys() == {"benchmark", "closes", "reference_closes", "as_of", "session_close"}
               and all(proof[k] == route[k] for k in ("source", "upstream"))
               and ("format" not in route or "exchange_rows" in proof)
               and data["closes"].keys() == data["reference_closes"].keys() == traded.keys()
               and all(data["closes"][k] is not None and data["reference_closes"][k] is not None
                       for k in traded)
               and proof["trade_date"] == reader.day and parse_timestamp(data["as_of"]) <= at
               and parse_timestamp(proof["received_time"]) <= parse_timestamp(data["as_of"])
               and parse_timestamp(data["session_close"]) == parse_timestamp(permit["calendar"]["session_close"]),
               "核价来源或日期与本次请求不符")
        return dict(data, **quote, batch_id=permit["batch_id"])

    def fetch(kind):
        reader.close_stage = kind
        load = None
        if any("format" in routes.get(k, {}) for k in (kind, kind + "_fallback")):
            from .closing_rows import closing_leg
            load = lambda: closing_leg(reader, kind, traded, permit["calendar"]["session_close"])
        if kind == "daily" and "financial_api" in plan:
            from .ths_schedule import native_route, daily_quote
            if native_route(plan, kind):
                load = lambda: daily_quote(reader, traded)
        result = reader.once(kind, {"daily": quotes, "reference": benchmark}[kind], with_route=True, load=load)
        if kind == "reference":
            from .closing_rows import check_distinct_receipts
            check_distinct_receipts(reader, result)
        return result

    def received():
        reader.close_stage = "decision"
        return max(parse_timestamp(reader.state["receipts"][k]["at"]) for k in ("context", "daily", "reference"))

    reader.close_stage = "archive"
    return auto_close(db, permit, fetch, clock=reader.checked_time, required_bytes=required_bytes,
                      decision_time=received, closing=closing)


def _close_at(plan):
    if plan.get("observation_only") or "daily" not in plan["routes"]:
        return time(15)
    at = time.fromisoformat(plan["daily_at"])
    _check(at.tzinfo is None and at >= time(15), "自动收盘时刻须为北京时间 15 点或以后")
    if "closing_at" in plan:
        earlier = time.fromisoformat(plan["closing_at"])
        _check(earlier.tzinfo is None and time(15) <= earlier < at, "封板实收须在收盘后、日线核对前")
        return earlier
    return at


def _execute(reader, key, action):
    jobs = reader.state["jobs"]
    job = jobs.get(key, {})
    now = reader.clock()
    if job.get("state") == "conflict":
        return job
    if "next" in job and now < parse_timestamp(job["next"]):
        return job

    def interrupted(state, *, delay=None, **fields):
        at = reader.clock()
        if delay is not None:
            fields["next"] = _utc(at + timedelta(seconds=delay))
        if key == "close":
            fields["stage"] = reader.close_stage
        jobs[key] = dict(state=state, at=_utc(at), **fields)
        reader.save()
        return jobs[key]

    try:
        result = action()
    except RequestPending as pending:
        return interrupted("waiting", next=_utc(pending.due))
    except EvidenceConflict:
        return interrupted("conflict")
    except TimeoutError:
        reason = "timeout"
    except ConnectionRefusedError:
        reason = "rate_limit"
    except OSError:
        reason = "unavailable"
    except _INVALID:
        reason = "rejected"
    else:
        jobs[key] = dict(result, at=_utc(reader.clock()))
        reader.save()
        return jobs[key]
    count = job.get("failures", 0) + 1
    delay = min(86400, reader.plan["retry_seconds"] * 2**min(count-1, 17))
    return interrupted(reason, failures=count, delay=delay)


def _cycle(db, plan, clock, required_bytes, current, finished, worker):
    if required_bytes is not None and not capacity(db, required_bytes)["enough"]:
        _check(not worker or worker.started, "调度启动时可用空间不足")
        return {"state": "capacity"}
    reader = Reader(db, plan, clock, current)
    if worker:
        worker.start(clock())
    independent = plan.get("events",{}).get("market_observation") is True
    events = {}
    if plan.get("observation_only"):
        from .local_observation import cycle
        result = cycle(db,reader)
    else:
        if "events" in plan:
            events["events"] = _execute(reader, "events", lambda: collect_events(
                reader, db, required_bytes, independent=independent))
        result = events | _market(db, reader, required_bytes, finished)
    if independent:
        from .market_news import scheduled
        result["briefs"] = _execute(reader, "briefs", lambda: scheduled(reader,db))
    return result


def _market(db, reader, required_bytes, finished):
    plan = reader.plan
    local = reader.clock().astimezone(CHINA)
    if local.date().isoformat() != reader.day:
        return {"state": "rollover"}
    reader._valid(local)
    if _scheduled_closure(local.date()):
        return {"state": "closed"}
    live = "intraday" in plan and local.time() < time(15)
    if live:
        phase = market_phase(local)
        if local.time() < time.fromisoformat(plan["intraday"]["prepare_at"]) or phase == "午休":
            return {"state": "pause"}
    elif "daily" not in plan["routes"]:
        return {"state": "finished"}
    elif local.time() < _close_at(plan):
        return {"state": "waiting"}
    if live:
        # An announcement timer can wake the coordinator before the next
        # market check. Never spend another quote budget on that wakeup.
        prior = finished.get("session")
        if (prior and local < parse_timestamp(prior["next"])
                and (prior["phase"] == phase or prior["state"] == "closed")):
            return {"session": prior}
        from .session_receipt import _Resume
        if "resume" not in finished:
            finished["resume"] = _Resume()
        name = "session-" + phase
        job = _execute(reader, name, lambda: collect_session(reader, db, _rights(reader, "intraday"),
                                                            _context, required_bytes, resume=finished["resume"]))
        current = dict(job, phase=phase)
        current["next"] = _utc(next_tick(plan["intraday"], local, current))
        finished["session"] = current
        return {"session": current}
    # A later news check must not re-run the same day's research or decisions.
    # On a fresh process, always confirm committed work against the actual archive.
    if finished.get("day") != reader.day:
        finished.clear()
        finished["day"] = reader.day
    summary = {}
    for name, task in (("close", collect_close), ("study", collect_study)):
        if name == "study" and ("study" not in plan or "close" not in finished):
            break
        if name not in finished:
            job = _execute(reader, name, lambda: task(reader, db, required_bytes))
            if job["state"] in ("new", "resume", "complete"):
                finished[name] = job
        else:
            job = finished[name]
        summary[name] = job
    return summary


def run(db, plan, *, once=False, required_bytes=None, clock=None, stop=None, report=None,
        current=None, ready=None, notice_auto=None):
    """Run in a dedicated process independent of browsers. No OS installation."""
    clock = clock or (lambda: datetime.now(timezone.utc))
    external_wait = stop is not None
    stop = stop or Event()
    db = Path(db)
    events_deadline = None
    events_seen = False
    revoked = Event()

    def active():
        return not (stop.is_set() or worker and worker.stopping()) and (not current or current())

    def dispatch_active():
        return not revoked.is_set() and active()

    def events_fresh():
        return "events" not in plan or events_deadline is not None and clock() < events_deadline

    def dispatch_window():
        if notice_auto is None:
            return nullcontext()
        from .notice_cli import authorize_window
        _check(not once and ready is None and current is not None and active() and start <= clock() < end,
               "受控派发只支持许可有效的前台持续调度")
        return authorize_window(db, notice_auto, plan, clock, dispatch_active, fresh=events_fresh)

    try:
        validate(plan)
        _check(not plan.get("observation_only") or notice_auto is None, "观察模式不允许派发")
        _close_at(plan)
        end = parse_timestamp(plan["valid_until"])
        start = parse_timestamp(plan["valid_from"])
        with (_exclusive(db, "scheduler", required_bytes) as fd,
              (nullcontext() if once else background.Worker(db, fd, ready)) as worker,
              dispatch_window() as notify):
            last = previous = None
            finished = {}
            while not stop.is_set() and not (worker and worker.stopping()):
                now = clock()
                if last and now >= end:
                    break
                _check(start <= now < end and (last is None or last <= now),
                       "授权未生效、已到期或本机时钟回拨")
                if current:
                    _check(current(), "本人配置或许可已变化，自动采集已暂停")
                result = _cycle(db, plan, clock, required_bytes, active, finished, worker)
                if notify is not None:
                    if "events" in plan:
                        job = result.get("events", {})
                        if job.get("state") == "events":
                            events_seen = True
                            stop_at = datetime.combine(now.astimezone(CHINA).date(),
                                                       time.fromisoformat(plan["events"]["end_at"]), CHINA)
                            events_deadline = min(parse_timestamp(job["next"]), stop_at)
                        elif job.get("state") == "waiting" or job.get("state") == "partial" and not events_seen:
                            # Before the first daily slot there may be no records to associate.
                            events_deadline = None
                        else:
                            # A failed disclosure feed cannot leave a previous clearance live.
                            revoked.set()
                    if now <= clock() < end and dispatch_active() and events_fresh():
                        notify()
                if report and result != previous:
                    report(result)
                previous = result
                if once or stop.is_set() or worker.stopping():
                    return result
                last = clock()
                _check(last >= now, "本机时钟回拨")
                if last >= end:
                    break
                today = last.astimezone(CHINA).date()
                if today != now.astimezone(CHINA).date():
                    continue
                midnight = datetime.combine(today + timedelta(days=1), time(), CHINA)
                due = datetime.combine(today, _close_at(plan), CHINA)
                if "observation" in result:
                    wake = parse_timestamp(result["observation"]["next"])
                elif "session" in result:
                    wake = parse_timestamp(result["session"]["next"])
                elif result.get("state") == "pause":
                    wake = next_tick(plan["intraday"], now, {})
                elif result.get("state") == "waiting":
                    wake = due
                elif result.get("state") == "capacity":
                    wake = last + timedelta(seconds=plan["retry_seconds"])
                elif "next" in result.get("study", {}):
                    wake = parse_timestamp(result["study"]["next"])
                elif "next" in result.get("close", {}):
                    wake = parse_timestamp(result["close"]["next"])
                else:
                    wake = midnight
                if "events" in result:
                    wake = min(wake, next_events(plan, last, result["events"]))
                if "next" in result.get("briefs",{}):
                    wake = min(wake, parse_timestamp(result["briefs"]["next"]))
                wake = min(wake, midnight, end)
                worker.update(last, wake, result)
                if external_wait:
                    stop.wait(max(0, (wake-last).total_seconds()))
                else:
                    # Recheck wall time after system sleep, even on a long market break.
                    while last < wake and active():
                        stop.wait(min(1, (wake-last).total_seconds()))
                        tick = clock()
                        _check(tick >= last, "本机时钟回拨")
                        last = tick
    except _INVALID as exc:
        raise ValueError("自动采集暂停，请核对许可、配置、时钟、单实例锁及恢复记录") from exc


def arguments(commands):
    parser = commands.add_parser("schedule", help="核准后在独立进程定时采集并冻结选股、复盘")
    parser.add_argument("profile", type=Path, nargs="?")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true", help="只处理当前到期的一轮")
    mode.add_argument("--check-quote", action="store_true", help="本人在机核准，一次核对单股盘中快照或 15:30 后当日日 K")
    mode.add_argument("--background", action="store_true", help="本人核准后脱离终端持续运行")
    mode.add_argument("--notice-auto", type=Path, metavar="FILE",
                      help="本人另行核准后，仅本次前台调度按限额派发当日新项，默认关闭")
    mode.add_argument("--stop", action="store_true", help="请求停止本库调度，无需原配置")
    mode.add_argument("--preview-10d", type=Path, metavar="FILE", help="只读预检近十日本地文件，离线")
    mode.add_argument("--import-dump", nargs=2, metavar=("KIND", "FILE"), help="核验并保存已授权本地导出")
    mode.add_argument("--request-preview-10d", action="store_true", help="联网签出并只读预检近十日，须专门授权")
    return parser


def execute(args, *, desktop_copy=None):
    window = getattr(args, "notice_auto", None)
    if getattr(args, "check_quote", False):
        from .quote_check import approve, inspect_quote
        _check(not args.profile and not any(getattr(args, key, None) for key in (
            "stop", "once", "background", "preview_10d", "request_preview_10d", "import_dump", "notice_auto")),
            "单股核对仅限本人在机确认，不能联用采集配置或其他操作")
        revision = owner.recovery_revision(args.db)
        owner_cli.verify(args.db)
        current = lambda: owner.recovery_revision(args.db) == revision
        with _exclusive(args.db, "scheduler", args.required_bytes):
            scope = approve(owner_cli.now, owner_cli.read_secret)
            reader = Reader(args.db, scope, owner_cli.now, current)
            print(inspect_quote(reader, scope))
        return
    if window is not None:
        _check(not any(getattr(args, key, None) for key in (
            "stop", "once", "background", "preview_10d", "request_preview_10d", "import_dump")),
            "受控派发只支持前台持续调度")
    if args.stop:
        _check(args.profile is None, "停止时只需指定业务库")
        owner_cli.verify(args.db)
        background.request_stop(args.db)
        print("已请求停止本库调度，请用 status 确认已停止。")
        return
    _check(args.profile, "需要本人核准的采集配置")
    raw = private_read(args.profile)
    plan = decode(raw)
    offline = getattr(args, "preview_10d", None) or getattr(args, "import_dump", None)
    request = getattr(args, "request_preview_10d", False)

    def key_digest():
        if offline or not isinstance(plan, dict):
            return ()
        hashes = []
        if "financial_api" in plan:
            from .ths_schedule import credential
            hashes.append(sha256(credential(plan).encode("ascii")).digest())
        if "tickflow_api" in plan:
            from .tickflow import credential
            hashes.append(sha256(credential(plan).encode("ascii")).digest())
        return tuple(hashes)

    try:
        validate(plan)
        approved_key = key_digest()
    except _INVALID as exc:
        raise ValueError("请核对采集配置和私有凭据") from exc
    # Bind the generation before the prompt so concurrent recovery cannot
    # transfer an old approval to the replacement credentials.
    revision = owner.recovery_revision(args.db)
    if desktop_copy is None:
        owner_cli.verify(args.db)
    else:
        _check(plan.get("observation_only") and args.background and not window and
               not (args.once or offline or request), "合并核准仅支持本人隔离观察")
        password = owner_cli.read_secret("核准隔离观察并配对本人电脑，请输入原口令　")
        try:
            owner.verify_owner(args.db,password,owner_cli.now())
            issued = owner_cli.now()
            grant = owner.pairing_code(args.db,password,"本人电脑",issued)
        finally:
            del password
        try:
            desktop_copy(issued,grant)
        finally:
            del grant

    def current():
        return (owner.recovery_revision(args.db) == revision and private_read(args.profile) == raw
                and key_digest() == approved_key)

    def emit(summary):
        print(json.dumps(summary, ensure_ascii=False), flush=True)

    def start(ready=None):
        run(args.db, plan, once=args.once, required_bytes=args.required_bytes,
            report=None if ready else emit, current=current, ready=ready, notice_auto=window)

    if offline or request:
        from .ths_dumps import local_file
        from .ths_schedule import collect_dump
        _check("market_dumps" in plan.get("financial_api", {}), "未获导出许可")
        with _exclusive(args.db, "scheduler", args.required_bytes):
            reader = Reader(args.db, plan, lambda: datetime.now(timezone.utc), current)
            if request:
                result = collect_dump(reader, "daily-k-10d", preview=True)
            elif args.preview_10d:
                result = local_file(reader, "daily-k-10d", args.preview_10d, preview=True)
            else:
                kind, path = args.import_dump
                result = local_file(reader, kind, Path(path))
            emit(result)
    elif args.background:
        _check(current(), "身份或配置变化，未启动")
        if desktop_copy is not None and (background.schedule_status(args.db) or {}).get("state")=="running":
            print("本库已有运行中的调度，不重复启动。")
            return
        background.launch(start)
        print("本库后台调度已启动。")
    else:
        start()
