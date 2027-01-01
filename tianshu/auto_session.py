"""Drive the existing intraday queues directly from approved source receipts."""
from datetime import datetime, time, timedelta
from functools import partial

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .collection_state import BASIC, HINTS, HINT_WINDOW
from .facts import _check, _fingerprint, _utc
from .operations import _read, writer
from .refresh import _latest, refresh_source
from .session_receipt import _Resume
from .session import market_phase, phase_end, _PHASES, _priority, _check_pacing
from .session_proof import market_minutes
from .session_store import ingest_session


def validate_settings(plan):
    opts = plan["intraday"]
    start = time.fromisoformat(opts["prepare_at"])
    budget = opts["refresh"]
    _check_pacing(budget)
    if "overseas" in opts:
        from .morning_market import check_grant
        from .session import _source
        check_grant(opts["overseas"], plan, _source, route=plan["routes"]["context"])
        _check(start.tzinfo is None and start < time(9, 10), "外围原件须随 09:10 截止前的首份名册到件")
    _check(opts.keys() - {"clock_policy", "signal_policy", "overseas"} == {"prepare_at", "refresh", "focus", "tick_seconds",
           "context_seconds", "base_seconds", "trip_after", "probe_size"}
           and start.tzinfo is None and start <= _PHASES[0][0]
           and all(type(opts[k]) is int and 0 < opts[k] <= 86400
                   for k in ("context_seconds", "tick_seconds", "base_seconds", "trip_after", "probe_size"))
           and budget.keys() - {"market_minutes", "market_at", "priority_seconds"} == {"limits", "batch_size", "focus_seconds"}
           and set(budget["limits"]) == {"event", "focus", "market"}
           and all(type(n) is int and n >= 0 for n in budget["limits"].values())
           and type(budget["batch_size"]) is int and budget["batch_size"] > 0
           and opts["tick_seconds"] <= budget.get("priority_seconds", budget["focus_seconds"])
           and isinstance(opts["focus"], list),
           "须核准盘前时刻、重点、分组、退避和采集预算")


def _controls(reader):
    plan = reader.plan
    routes, opts = plan["routes"], plan["intraday"]
    policy = {k: opts[k] for k in ("base_seconds", "trip_after", "probe_size")}
    for name in ("primary", "fallback"):
        if name in routes:
            policy[name] = {k: routes[name][k] for k in ("source", "upstream")}
    if routes["primary"].get("format") in BASIC:
        policy["basic"] = {k: routes["primary"][k] for k in ("format", "version", "valid_seconds")}
    if "moves" in routes:
        subscription = {k: routes["moves"][k] for k in ("source", "upstream")}
        if subscription != policy["primary"]:
            policy["subscription"] = subscription
    return dict(policy, timeout_ms=plan["timeout_ms"], trade_date=reader.day,
                evidence_ref=plan["evidence_ref"], batch_id=plan["batch_id"])


def _prepare(reader, db, rights, phase, validate_context, required_bytes, resume):
    opts = reader.plan["intraday"]
    previous = None
    if db.exists():
        with _read(db) as con:
            latest = _latest(con)
        if latest and latest[1] == reader.day:
            _check(latest[2] == rights["batch_id"], "当前盘中批次已切换")
            previous, original = resume.read(latest)
            _check(all(original[k] == value for k, value in rights.items())
                   and previous.get("focus", []) == opts["focus"]
                   and market_minutes(previous["refresh"]) == market_minutes(opts["refresh"])
                   and previous["refresh"].get("market_at") == opts["refresh"].get("market_at")
                   and previous["refresh"].get("priority_seconds") == opts["refresh"].get("priority_seconds")
                   and all(previous["refresh"].get(k) == v for k, v in opts["refresh"].items()),
                   "当日获准批次或预算已变更")
    now = reader.checked_time()
    prior = reader.state.get("session_context")
    if previous and prior and original["calendar"]["phase"] == phase and prior["phase"] == phase:
        _check(prior["digest"] == _fingerprint(original), "当日盘中许可与采集记录不符")
        if now < parse_timestamp(prior["next"]):
            return True
    data, received, _ = reader.request("context", "intraday", phase=phase)
    validate_context(reader, data, received)
    _check(market_phase(received) == phase, "交易阶段已变化")
    if not data["calendar"]["is_open"]:
        return False
    _check(data.keys() - {"market_roster", "clock_samples", "overseas"} == {"calendar", "master"}
           and data["calendar"]["phase"] == phase, "盘中名册或阶段不符")
    permit = dict(rights, calendar=data["calendar"], master=data["master"])
    if "clock_policy" in opts:
        permit["clock_policy"] = opts["clock_policy"]
    if "signal_policy" in opts and opts["signal_policy"]["trade_date"] == reader.day:
        permit["signal_policy"] = opts["signal_policy"]
    if "market_roster" in data:
        permit["market_roster"] = data["market_roster"]
    snapshot = dict(previous) if previous else dict(mode="intraday", trade_date=reader.day,
        batch_id=rights["batch_id"], observations=[], focus=opts["focus"], refresh=opts["refresh"])
    snapshot.pop("screen", None)
    # One optional delivery on the existing context request. A later context
    # neither republishes the originals nor re-dates their first receipt.
    snapshot.pop("overseas", None)
    if "overseas" in data:
        _check("overseas" in opts and not previous and phase == "盘前" and isinstance(data["overseas"], list),
               "外围观测仅限获准的首份盘前名册")
        permit["overseas"] = opts["overseas"]
        snapshot["overseas"] = []
        for item in data["overseas"]:
            _check(isinstance(item, dict) and "received_time" not in item
                   and isinstance(item.get("payload"), dict) and "known_at" not in item["payload"],
                   "外部回包不能声称本机首知或到件时刻")
            snapshot["overseas"].append(dict(item, received_time=_utc(received),
                                             payload=dict(item["payload"], known_at=_utc(received))))
    history = list(snapshot.get("clock_samples", []))
    for sample in data.get("clock_samples", []):
        _check(parse_timestamp(sample["known_at"]) <= received, "校时证据尚未收到")
        if sample not in history:
            history.append(sample)
    if history:
        snapshot["clock_samples"] = history
    if not previous or original != permit or previous.get("clock_samples", []) != history:
        snapshot["as_of"] = _utc(received)
        now = reader.checked_time()
        _check(phase == market_phase(now), "阶段已经切换")
        ingest_session(db, snapshot, permit, now, guarded=True, required_bytes=required_bytes)
    reader.state["session_context"] = dict(phase=phase, digest=_fingerprint(permit), at=_utc(received),
                                          next=_utc(received + timedelta(seconds=opts["context_seconds"])))
    reader.save()
    return True


def _hint(reader, rows, basic, *, active_hints=None, deadline=None, tick_deadline=None):
    """One optional low-frequency observation, never a priority price lane."""
    from .quote_rows import hint_code
    now = reader.checked_time()
    phase = market_phase(now)
    if (phase not in ("上午连续竞价", "下午连续竞价")
            or now + HINT_WINDOW >= min(phase_end(now), parse_timestamp(reader.plan["valid_until"]))):
        return None
    routes = reader.plan["routes"]
    if "events" in reader.plan:
        from .auto_events import next_events
        next_notice = next_events(reader.plan, now, reader.state["jobs"].get("events", {}))
        deadline = min(next_notice, deadline) if deadline else next_notice
        if now + HINT_WINDOW >= deadline:
            return None
    # Check spare time before choosing between a public request and a local
    # fallback. Neither can borrow time from the main quote queues.
    bounds = [phase_end(now), parse_timestamp(reader.plan["valid_until"])]
    bounds.extend(t for t in (deadline, tick_deadline) if t is not None)
    cutoff = min(bounds) - timedelta(milliseconds=250)
    public_ready = (tick_deadline is not None and reader.plan["timeout_ms"] >= 1000
                    and cutoff >= now + timedelta(seconds=1))
    after = reader.state.get("hint_after", {})
    choices = []
    if "breadth_hint" in routes:
        choices.append((1, after.get("changedist", ""), "breadth_hint", None))
    for name in ("quote_hint", "tickflow_hint"):
        if name not in routes:
            continue
        for row in rows:
            key = row["entity_id"]
            current = active_hints and active_hints.get(key)
            if (row["status"] != "缺失" or row.get("previous_quote") or not _priority(row)
                    or current and (name == "quote_hint" or current["source"] == "TickFlow")
                    or key in basic and now < parse_timestamp(basic[key]["display_until"])):
                continue
            try:
                symbol = hint_code([key])
            except ValueError:
                continue  # Unsupported by this endpoint, not by the whole roster.
            if name == "tickflow_hint":
                from .tickflow import query_for
                symbol = "tickflow:" + query_for([key])["symbols"]
            move = any(e["kind"] == "move" and e["active"] for e in row.get("events", ()))
            choices.append((0 if move else 1, after.get(symbol, ""), name, key))
    def eligible(choice):
        _, due, name, _ = choice
        if due and now < parse_timestamp(due):
            return False
        if routes[name]["url"].startswith("https://") and not public_ready:
            return False
        if "tickflow_hint" in routes:
            provider = "tickflow" if name == "tickflow_hint" else "ashareapi"
            usage = reader.state.get("budgets", {}).get(provider, {})
            route = routes[name]
            return (not usage.get("paused") and usage.get("count", 0) < route["daily_limit"]
                    and (not usage.get("retry_at") or now >= parse_timestamp(usage["retry_at"]))
                    and (not usage.get("last") or now >= parse_timestamp(usage["last"]) +
                         timedelta(milliseconds=route["min_interval_ms"])))
        return True
    choices = [c for c in choices if eligible(c)]
    # Only suppress a time-free quote for the same stock. A live low-frequency
    # hint never blocks an upgrade, and a throttled upgrade cannot block fallback.
    upgrades = {key for _, _, name, key in choices if name == "tickflow_hint"}
    choices = [c for c in choices if c[2] != "quote_hint" or c[3] not in upgrades]
    if not choices:
        return None
    _, _, name, entity = min(choices)
    query = {"entity_id": [entity]} if entity else {}
    if routes[name]["url"].startswith("https://"):
        query["_hint_deadline"] = cutoff
    body, at, raw = reader.request(name, "intraday", phase=phase, **query)
    endpoint = "tickflow-quotes" if name == "tickflow_hint" else HINTS[name].split("-")[1]
    return endpoint, body, raw, at, entity


def collect_session(reader, db, rights, validate_context, required_bytes, *, resume=None):
    start = reader.checked_time()
    phase = market_phase(start)
    tick_deadline = next_tick(reader.plan["intraday"], start, {})
    resume = resume or _Resume()
    if not _prepare(reader, db, rights, phase, validate_context, required_bytes, resume):
        return dict(state="closed")
    if phase == "盘前":
        return dict(state="prepared", phase=phase)

    def fetch(kind, entities, *, sweep_at=None):
        _check(market_phase(reader.checked_time()) == phase, "阶段已经切换")
        route = reader.plan["routes"][kind]
        if kind == "primary" and "financial_api" in reader.plan:
            from .ths_schedule import native_route, session_prices
            if native_route(reader.plan, kind):
                prices = session_prices(reader, entities, phase, sweep_at=sweep_at)
                if prices:
                    reader.state.pop("moves_before_quotes", None)
                return prices
        query = {} if route.get("format") == "akshare-spot-em" else {"entity_id": entities}
        data, at, raw = reader.request(kind, "intraday", phase=phase, _sweep_at=sweep_at, **query)
        if kind in ("primary", "fallback"):
            reader.state.pop("moves_before_quotes", None)
        if route.get("format") in BASIC:
            from .quote_rows import basic_rows
            _check(market_phase(at) == phase, "基础观察回包阶段不符")
            return basic_rows(route, data, raw, resume.permit["master"]["securities"], entities, at)
        if "format" in route:
            from .quote_rows import packets as project_quotes
            _check(market_phase(at) == phase, "盘中回包阶段不符")
            return project_quotes(route["format"], data, entities, reader.day, reader.plan["batch_id"],
                                  route["source"], route["upstream"], at, route["valid_seconds"])
        _check(market_phase(at) == phase and isinstance(data, list), "盘中回包阶段或封装不符")
        # The adapter records arrival after the entire response. Never trust
        # remote claims of how quickly this machine received a tick.
        packets = []
        for p in data:
            if isinstance(p, dict) and "received_time" not in p:
                packets.append(dict(p, received_time=_utc(at)))
            else:
                packets.append(None)
        return packets

    moves = []
    missed = False
    # An event pull and a quote can share a provider's minimum interval.
    # A resumed wait must spend the next slot on the queued quotes.
    if "moves" in reader.plan["routes"] and reader.state.get("moves_before_quotes") != phase:
        try:
            moves = fetch("moves", [])
            reader.state["moves_before_quotes"] = phase
        except (ValueError, OSError, RecursionError):
            missed = True
    inactive = {k for k in ("primary", "fallback") if "format" in reader.plan["routes"].get(k, {})
                and phase not in ("上午连续竞价", "下午连续竞价")}
    auction = None
    if "financial_api" in reader.plan and phase not in ("上午连续竞价", "下午连续竞价"):
        from .ths_schedule import auction_receipt, native_route
        if native_route(reader.plan, "primary"):
            if reader.plan["financial_api"]["auction"] and phase in ("开盘竞价可撤单", "开盘竞价不可撤单", "开盘撮合"):
                auction = partial(auction_receipt, reader)
            else:
                inactive.add("primary")
    hint = partial(_hint, reader, tick_deadline=tick_deadline) if HINTS.keys() & reader.plan["routes"].keys() else None
    sweep = reader.state.setdefault("market_sweep", {}) if "market_at" in reader.plan["intraday"]["refresh"] else None

    with writer(db, required_bytes=required_bytes):
        stats = refresh_source(db, _controls(reader), fetch, clock=reader.checked_time, events=moves,
                               inactive=inactive, _resume=resume, _hint=hint, _sweep=sweep, _auction=auction)
    reader.state.pop("moves_before_quotes", None)
    degraded = (missed or stats.get("primary_retry_at") or stats.get("fallback_retry_at") or stats.get("bulk_backoff")
                or stats.get("hint_unavailable") or stats["rejected"] or stats["cancelled"] or stats["backoff"]
                or inactive and stats["waiting"] or auction is not None and stats["coverage"]["missing"]
                or any(c["state"] != "正常" for c in stats["circuits"].values())
                or any(b["status"] != "ok" for b in stats["batches"]))
    return dict(state="partial" if degraded else "observed",
                phase=phase, accepted=stats["accepted"], rejected=stats["rejected"],
                screens=stats["screens"], waiting=len(stats["waiting"]), formal=stats["formal"],
                **({"hint_received": stats.get("hint_received", 0)} if hint else {}),
                **({"basic_received": stats.get("basic_received", 0)}
                   if reader.plan["routes"]["primary"].get("format") in BASIC else {}))


def next_tick(opts, start, job):
    local = start.astimezone(CHINA)
    phase = market_phase(start)
    targets = [datetime.combine(local.date(), at, CHINA) for at, _ in _PHASES if at > local.time()]
    if job.get("state") == "closed":
        return datetime.combine(local.date(), time(15), CHINA)
    if job.get("phase") == phase and "next" in job:
        targets.append(parse_timestamp(job["next"]))
    elif phase not in ("午休", "收盘及盘后", "盘前"):
        targets.append(start + timedelta(seconds=opts["tick_seconds"]))
        # A long focus interval cannot skip an explicitly scheduled sweep,
        # including the last minute before a phase change.
        for label in opts.get("refresh", {}).get("market_at", []):
            slot = datetime.combine(local.date(), time.fromisoformat(label), CHINA)
            if slot > local:
                targets.append(slot)
    elif phase == "盘前":
        prepare = datetime.combine(local.date(), time.fromisoformat(opts["prepare_at"]), CHINA)
        if start < prepare:
            targets.append(prepare)
    return min(targets) if targets else start
