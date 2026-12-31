"""Owner-declared holdings and local watch history. No account or execution adapter."""

from math import ceil

from contracts.observation import parse_timestamp
from .journal import _transaction, _utc, daily_deadline
from .facts import _canonical, _check, _fingerprint
from .positions import (_PARTS, _active, _basis_changes, _declarations, _pending_basis, _present,
                        _quotes, _state, _validate, _values, crossings)

_STATUS = {"eligible": "入选", "observe": "观察", "blocked": "风险拦截", "no_match": "未入选"}


def _init(con):
    con.execute("""CREATE TABLE tracking_changes(
        mode TEXT NOT NULL, change_id TEXT NOT NULL, signal_id TEXT NOT NULL,
        recorded_at TEXT NOT NULL, record TEXT NOT NULL, digest TEXT NOT NULL, PRIMARY KEY(mode,change_id),
        FOREIGN KEY(mode,signal_id) REFERENCES signals(mode,signal_id))""")
    con.execute("""CREATE TABLE tracking_alerts(
        mode TEXT NOT NULL, signal_id TEXT NOT NULL, previous_id TEXT NOT NULL,
        kind TEXT NOT NULL, change_id TEXT NOT NULL, known_at TEXT NOT NULL,
        PRIMARY KEY(mode,signal_id,kind),
        FOREIGN KEY(mode,signal_id) REFERENCES signals(mode,signal_id),
        FOREIGN KEY(mode,previous_id) REFERENCES signals(mode,signal_id),
        FOREIGN KEY(mode,change_id) REFERENCES tracking_changes(mode,change_id))""")


def _bind(data, quotes):
    pair = quotes.get((data["mode"], data["signal_id"]))
    _check(pair and pair[1]["entity_id"] == data["entity_id"] and pair[1]["name"] == data["name"]
           and parse_timestamp(pair[0]["as_of"]) <= parse_timestamp(data["known_at"]),
           "证券、名称、用途或获知时间不匹配原判定")


def _changes(con, quotes):
    history = {}
    for data, _ in _declarations(con):
        _bind(data, quotes)
        history.setdefault((data["mode"], data["entity_id"]), []).append(data)
    return history


def save_tracking(db, data, now, *, demo=False):
    """Append a confirmed manual change. Repeating the same request is harmless."""
    _check(isinstance(data, dict) and (data.get("mode") == "synthetic") == demo and db.exists(),
           "跟踪用途或原判定留档不符")
    with _transaction(db, now) as (con, instant):
        if not _present(con):
            _init(con)
        quotes = _quotes(con)
        if "signal_id" not in data:
            # The user can identify a row by exchange, name and date without
            # copying service-side keys. Never match on an ambiguous name alone.
            day = data.get("trade_date")
            keys = [k for (m, k), (run, row) in quotes.items()
                    if m == data.get("mode") and run["trade_date"] == day
                    and row["entity_id"] == data.get("entity_id") and row.get("name") == data.get("name")]
            _check(len(keys) == 1, "请选择有唯一原判记录的证券与交易日")
            data = dict(data, signal_id=keys[0])
            data.pop("trade_date")
        _validate(data, now)
        _bind(data, quotes)
        mode, key = data["mode"], data["change_id"]
        record = _canonical(data)
        old = con.execute("SELECT record FROM tracking_changes WHERE mode=? AND change_id=?",
                          (mode, key)).fetchone()
        if old:
            _check(old[0] == record, "相同变更编号不能覆盖已有申报")
            return 0
        changes = _changes(con, quotes).get((mode, data["entity_id"]), [])
        _check(not changes or changes[-1]["recorded_at"] <= instant, "本机时钟早于已有申报")
        state = _state(changes, instant)
        for part in _PARTS.intersection(data, state):
            prior = state[part]
            _check(parse_timestamp(data["known_at"]) > parse_timestamp(prior["known_at"])
                   and parse_timestamp(data["effective_at"]) >= parse_timestamp(prior["effective_at"]),
                   "旧变更或同一时刻的冲突不能覆盖已有申报")
        con.execute("INSERT INTO tracking_changes VALUES(?,?,?,?,?,?)",
                    (mode, key, data["signal_id"], instant, record, _fingerprint([instant, record])))
        return 1


def _triggers(state, old, row):
    active = _active(state)
    if not active:
        return
    if old["status"] != row["status"]:
        yield "status", active["change_id"], f"原判定由{_STATUS[old['status']]}变为{_STATUS[row['status']]}"
    watch = state.get("watch", {}).get("watch")
    if not watch or not watch["active"]:
        return
    for kind, reason in crossings(watch, old, row):
        yield kind, active["change_id"], "收盘价" + reason


def record_tracking(con, run, now):
    """Called inside archive.save after all new signals have been inserted."""
    if not _present(con) or run["mode"] == "historical":
        return
    _check(con.in_transaction, "跟踪提醒须与收盘留档同一事务")
    mode, at = run["mode"], _utc(run["as_of"])
    if at > _utc(now):
        return
    quotes = _quotes(con)
    history = _changes(con, quotes)
    basis = _basis_changes(quotes)
    # A late backfill must not retroactively manufacture a crossing.
    for row in run["rows"]:
        entity = row["entity_id"]
        changes = history.get((mode, entity))
        if not changes:
            continue
        latest = [r for (m, _), (_, r) in quotes.items() if m == mode and r["entity_id"] == entity]
        if len(latest) < 2 or latest[0]["signal_id"] != row["signal_id"]:
            continue
        old = latest[1]
        if old["name"] != row["name"]:
            continue
        current = set(_triggers(_state(changes, _utc(now), row["name"]), old, row))
        state = _state(changes, at, row["name"])
        for kind, change, title in _triggers(state, old, row):
            if (kind, change, title) not in current:
                continue
            if kind in ("above", "below") and _pending_basis(state["watch"], quotes, basis, at):
                continue
            con.execute("""INSERT INTO tracking_alerts VALUES (?,?,?,?,?,?)
                ON CONFLICT(mode,signal_id,kind) DO NOTHING""",
                        (mode, row["signal_id"], old["signal_id"], kind, change, _utc(now)))


def _alert(mode, row, kind, title, at):
    return dict(mode=mode, entity_id=row["entity_id"], name=row["name"], signal_id=row["signal_id"],
                kind=kind, title=title, price=row["price"], known_at=at)


def _alerts(con, quotes, history, basis):
    for mode, signal, previous, kind, change, at in con.execute("SELECT * FROM tracking_alerts"):
        run, row = quotes[mode, signal]
        old_run, old = quotes[mode, previous]
        _check(mode != "historical" and old["entity_id"] == row["entity_id"]
               and _utc(old_run["as_of"]) < _utc(run["as_of"]) <= _utc(at),
               "跟踪提醒与前后两次判定不符")
        # A later edit, even at the same clock tick, cannot change this alert.
        changes = history[mode, row["entity_id"]]
        revision = [x for x in changes if x["change_id"] == change]
        state = _state(revision, _utc(run["as_of"]))
        matches = [title for code, key, title in _triggers(state, old, row) if (code, key) == (kind, change)]
        _check(len(matches) == 1, "提醒与当时的关注或持仓不符")
        # Preserve and verify legacy records, but never present a crossing
        # or status change attributed to a different declared security.
        if old["name"] != row["name"] or row["name"] != revision[0]["name"]:
            continue
        if kind in ("above", "below") and _pending_basis(revision[0], quotes, basis, _utc(run["as_of"])):
            continue
        if kind in ("above", "below") and any(
                "watch" in other and other["recorded_at"] < _utc(at)
                and parse_timestamp(other["known_at"]) > parse_timestamp(revision[0]["known_at"])
                for other in changes):
            # Older versions could use the watch bundled with an active
            # position even after the watch itself had been cancelled.
            continue
        yield _alert(mode, row, kind, matches[0], at)


def check_tracking(con):
    """Validate optional tracking data on a candidate backup without editing it."""
    if not _present(con):
        return
    try:
        quotes = _quotes(con)
        history = _changes(con, quotes)
        basis = _basis_changes(quotes)
        list(_alerts(con, quotes, history, basis))
        from .watch import intraday_alerts
        list(intraday_alerts(con, history, quotes, basis))
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("跟踪档案损坏或缺少关联信号") from exc


def _declaration(state, part, name, quotes, basis, instant):
    change = state.get(part)
    if not change:
        return None
    value = {k: str(v) if k in ("above", "below", "cost") and v is not None else v
             for k, v in change[part].items() if k != "reentry"}
    if change["name"] != name:
        if value.get("status") == "closed":
            return None
        value["unmatched_name"] = change["name"]
    day = _pending_basis(change, quotes, basis, instant)
    if day and value.get("status") != "closed":
        value["basis_change"] = day
    return value | {k: change[k] for k in ("effective_at", "known_at", "recorded_at")}


def public_tracking(db, now, demo):
    result = {"items": [], "alerts": []}
    if not db.exists():
        return result
    with _transaction(db, now) as (con, instant):
        if not _present(con):
            return result
        quotes = _quotes(con)
        history = _changes(con, quotes)
        basis = _basis_changes(quotes)
        alerts = result["alerts"]
        alerts.extend(a for a in _alerts(con, quotes, history, basis)
                      if (a["mode"] == "synthetic") == demo and a["known_at"] <= instant)
        if not demo:
            from .watch import intraday_alerts
            alerts.extend(a for a in intraday_alerts(con, history, quotes, basis) if a["known_at"] <= instant)
        holds, daily = {}, {}
        if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='news_events'").fetchone():
            from .events import event_holds, events_for_connection
            daily = event_holds(con, now)
            for event in events_for_connection(con, now, demo):
                key = event["mode"], event["entity_id"]
                signal = event["signal_id"]
                if event["mode"] != "daily" and event["current"] and event["hold"] and holds.get(key) != "block":
                    holds[key] = event["hold"]
                at = _utc(event["imported_at"])
                if _active(_state(history.get(key, []), at)):
                    row = quotes[event["mode"], signal][1]
                    kind = {"official": "官方事实", "report": "媒体报道", "rumor": "传闻待核",
                            "analysis": "研究解读"}[event["kind"]]
                    action = {"publish": "发布", "correct": "更正", "withdraw": "撤回",
                              "resolve": "解除"}[event["action"]]
                    alerts.append(_alert(event["mode"], row, "event", f"{kind} · {action} · {event['title']}", at))
        seen = set()
        for (mode, signal), (run, row) in quotes.items():
            key = mode, row["entity_id"]
            if key not in history or (mode == "synthetic") != demo or _utc(run["as_of"]) > instant:
                continue
            changes = history[key]
            deadline = parse_timestamp(run["expires_at"])
            if mode == "daily":
                deadline = daily_deadline(run["trade_date"], deadline)
            expired = deadline <= now or row["notification"] == "已过期"
            if (mode == "daily" and row["status"] == "eligible" and deadline <= now
                    and _active(_state(changes, _utc(deadline), row["name"]))):
                alerts.append(_alert(mode, row, "expired", "原入选已过有效期", deadline.isoformat()))
            if key in seen:
                continue
            seen.add(key)
            state = _state(changes, instant)
            if not _active(state):
                continue
            watch = _declaration(state, "watch", row["name"], quotes, basis, instant)
            position = _declaration(state, "position", row["name"], quotes, basis, instant)
            # A daily price is always tied to its own source timestamp.
            # No replacement of a previously declared sellable amount by quantity.
            result["items"].append(dict(mode=mode, entity_id=row["entity_id"], name=row["name"],
                                        signal_id=signal, trade_date=run["trade_date"], status=row["status"],
                                        source_time=row["source_time"], price=row["price"], expired=expired,
                                        watch=watch if watch and watch["active"] else None,
                                        position=position,
                                        hold=daily.get(signal) if mode == "daily" else holds.get(key),
                                        market_value=None, pnl=None, pnl_pct=None, weight_pct=None))
        _values(result["items"])
        if not demo and any(item["mode"] == "daily" for item in result["items"]):
            from .holding_session import holding_view, watch_warnings
            from .session_store import session_at
            session = session_at(con, now, False)
            view = holding_view(result["items"], session, now)
            if view["total"]:
                if session and session.get("unavailable"):
                    view["unavailable"] = session["unavailable"]
                view["live"] = (session or {}).get("mode") == "intraday"
                result["intraday"] = view
            for item, risks in watch_warnings(result["items"], session, view["rows"], now):
                item["watch_risks"] = risks
                item["watch_checked_at"] = session["checked_at"]
            if session and "refresh_after_ms" in session and (
                    view["total"] or any("watch_risks" in item for item in result["items"])):
                # A held quote or a paused signal can expire before the grant.
                tracked = {item["entity_id"] for item in result["items"] if item["mode"] == "daily"}
                ends = [parse_timestamp(row["valid_until"]) for row in view["rows"] if row["valid_until"]]
                ends.extend(parse_timestamp(s["expires_at"]) for row in session["rows"] if row["entity_id"] in tracked
                            for s in row.get("intraday_signals", ()) if s["phase"] == session["phase"])
                result["refresh_after_ms"] = min([session["refresh_after_ms"]] +
                    [ceil((end - now).total_seconds() * 1000) for end in ends if end > now])
        alerts.sort(key=lambda a: parse_timestamp(a["known_at"]), reverse=True)
        return result
