"""Owner-declared holdings and local watch history. No account or execution adapter."""

from decimal import Decimal, ROUND_HALF_UP, localcontext
import json

from contracts.observation import parse_timestamp
from tools.verify_daily import normalized_id
from .archive import _checked_runs, _transaction, _utc, daily_deadline
from .pipeline import _canonical, _fingerprint

_FIELDS = {"change_id", "signal_id", "mode", "entity_id", "name", "confirmed", "effective_at", "known_at"}
_PARTS = {"watch", "position"}
_STATUS = {"eligible": "入选", "observe": "观察", "blocked": "风险拦截", "no_match": "未入选"}


def _check(ok, message):
    if not ok:
        raise ValueError(message)


def _present(con):
    names = con.execute("""SELECT name FROM sqlite_master WHERE type='table'
                           AND name IN ('tracking_changes','tracking_alerts')""").fetchall()
    _check(len(names) != 1, "跟踪记录或提醒表缺失")
    return bool(names)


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


def _money(value):
    if value is None:
        return
    _check(type(value) in (Decimal, int), "金额须用人民币元数字或留空")
    number = Decimal(value)
    _check(number.is_finite() and number >= 0 and abs(number.as_tuple().exponent) <= 256
           and number.adjusted() <= 256, "金额无效或超出可核算范围")


def _validate(data, now, *, by_date=False):
    key = "trade_date" if by_date else "signal_id"
    fields = (_FIELDS - {"signal_id"}) | {key}
    _check(isinstance(data, dict) and fields < data.keys() <= fields | _PARTS
           and data["confirmed"] is True and data["mode"] in ("daily", "historical", "synthetic"),
           "须由本人确认跟踪变更，不接受账户或交易字段")
    for field in ("change_id", key, "entity_id", "name"):
        normalized_id(data[field])
    _check(parse_timestamp(data["effective_at"]) <= parse_timestamp(data["known_at"]) <= now,
           "生效、获知或当前时刻不符")
    if "watch" in data:
        watch = data["watch"]
        _check(isinstance(watch, dict) and watch.keys() == {"active", "above", "below"}
               and type(watch["active"]) is bool, "关注或价格提醒字段不符")
        high, low = watch["above"], watch["below"]
        for level in (high, low):
            _money(level)
            _check(level is None or watch["active"] and level > 0, "未关注或提醒价无效")
        _check(high is None or low is None or high > low, "上穿价须高于下穿价")
    if "position" in data:
        pos = data["position"]
        _check(isinstance(pos, dict) and pos.keys() == {"cost", "quantity", "status", "sellable"}
               and pos["status"] in ("held", "closed", "unknown"), "持仓申报字段或状态无效")
        _money(pos["cost"])
        qty, available = pos["quantity"], pos["sellable"]
        _check(all(x is None or type(x) is int and 0 <= x < 2 ** 53 for x in (qty, available))
               and (available is None or qty is not None and available <= qty)
               and (pos["status"] == "closed") == (qty == 0),
               "数量、可卖量与申报状态冲突，股数须为非负整数或留空")


def _quotes(con):
    # Point to the original frozen value, never a separately supplied price.
    return {(run["mode"], row["signal_id"]): (run, row)
            for run in _checked_runs(con) for row in run["rows"]}


def _bind(data, quotes):
    pair = quotes.get((data["mode"], data["signal_id"]))
    _check(pair and pair[1]["entity_id"] == data["entity_id"] and pair[1]["name"] == data["name"]
           and parse_timestamp(pair[0]["as_of"]) <= parse_timestamp(data["known_at"]),
           "证券、名称、用途或获知时间不匹配原判定")


def _declarations(con, *, daily=False):
    scope = " WHERE mode='daily'" if daily else ""
    for mode, key, signal, at, raw, digest in con.execute("SELECT * FROM tracking_changes" + scope + " ORDER BY rowid"):
        _check(digest == _fingerprint([at, raw]), "跟踪申报内容或留档时间已改变")
        data = json.loads(raw, parse_float=Decimal)
        _validate(data, parse_timestamp(at))
        _check((mode, key, signal) == (data["mode"], data["change_id"], data["signal_id"]),
               "跟踪记录与原始申报不一致")
        yield data | {"recorded_at": at}, digest


def _changes(con, quotes):
    history = {}
    for data, _ in _declarations(con):
        _bind(data, quotes)
        history.setdefault((data["mode"], data["entity_id"]), []).append(data)
    return history


def _state(changes, at, name=None):
    """Independent revisions allow unwatching without discarding a holding."""
    state = {}
    for data in changes:
        if data["recorded_at"] <= at:
            for part in _PARTS.intersection(data):
                state[part] = data
    # Select the latest revision of each part before checking the name.
    # Filtering the history first could revive an old price alert after removal.
    if name is not None:
        return {part: data for part, data in state.items() if data["name"] == name}
    return state


def _active(state):
    if state.get("watch", {}).get("watch", {}).get("active"):
        return state["watch"]
    pos = state.get("position")
    if pos and pos["position"]["status"] != "closed":
        return pos
    return None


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


def crossings(watch, old, row):
    before, after = Decimal(old["price"]), Decimal(row["price"])
    high, low = watch["above"], watch["below"]
    if high is not None and before < high <= after:
        yield "above", f"上穿 {high} 元"
    if low is not None and before > low >= after:
        yield "below", f"下穿 {low} 元"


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
        for kind, change, title in _triggers(_state(changes, at, row["name"]), old, row):
            if (kind, change, title) not in current:
                continue
            con.execute("""INSERT INTO tracking_alerts VALUES (?,?,?,?,?,?)
                ON CONFLICT(mode,signal_id,kind) DO NOTHING""",
                        (mode, row["signal_id"], old["signal_id"], kind, change, _utc(now)))


def _alert(mode, row, kind, title, at):
    return dict(mode=mode, entity_id=row["entity_id"], name=row["name"], signal_id=row["signal_id"],
                kind=kind, title=title, price=row["price"], known_at=at)


def _alerts(con, quotes, history):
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
        list(_alerts(con, quotes, history))
        from .watch import intraday_alerts
        list(intraday_alerts(con, history, quotes))
    except (KeyError, TypeError, OverflowError, RecursionError) as exc:
        raise ValueError("跟踪档案损坏或缺少关联信号") from exc


def _declaration(state, part, name):
    change = state.get(part)
    if not change:
        return None
    value = {k: str(v) if k in ("above", "below", "cost") and v is not None else v
             for k, v in change[part].items()}
    if change["name"] != name:
        if value.get("status") == "closed":
            return None
        value["unmatched_name"] = change["name"]
    return value | {k: change[k] for k in ("effective_at", "known_at", "recorded_at")}


def _percent(num, den):
    return str((num * 100 / den).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _values(items):
    with localcontext() as context:
        context.prec = 1060
        for mode in {item["mode"] for item in items}:
            held = [r for r in items if r["mode"] == mode and r["position"]
                    and r["position"]["status"] != "closed"]
            for item in held:
                pos = item["position"]
                if pos["quantity"] is None or pos["status"] != "held" or pos.get("unmatched_name"):
                    continue
                price = Decimal(item["price"])
                item["market_value"] = str(price * pos["quantity"])
                if pos["cost"] is not None:
                    cost = Decimal(pos["cost"])
                    item["pnl"] = str((price - cost) * pos["quantity"])
                    if cost:
                        item["pnl_pct"] = _percent(price - cost, cost)
            # A partial or mixed-date portfolio cannot provide a denominator.
            if len({r["trade_date"] for r in held}) != 1 or any(r["market_value"] is None for r in held):
                continue
            total = sum(Decimal(r["market_value"]) for r in held)
            for item in held:
                item["weight_pct"] = _percent(Decimal(item["market_value"]), total)


def public_tracking(db, now, demo):
    result = {"items": [], "alerts": []}
    if not db.exists():
        return result
    with _transaction(db, now) as (con, instant):
        if not _present(con):
            return result
        quotes = _quotes(con)
        history = _changes(con, quotes)
        alerts = result["alerts"]
        alerts.extend(a for a in _alerts(con, quotes, history)
                      if (a["mode"] == "synthetic") == demo and a["known_at"] <= instant)
        if not demo:
            from .watch import intraday_alerts
            alerts.extend(a for a in intraday_alerts(con, history, quotes) if a["known_at"] <= instant)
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
            watch = _declaration(state, "watch", row["name"])
            # A daily price is always tied to its own source timestamp.
            # No replacement of a previously declared sellable amount by quantity.
            result["items"].append(dict(mode=mode, entity_id=row["entity_id"], name=row["name"],
                                        signal_id=signal, trade_date=run["trade_date"], status=row["status"],
                                        source_time=row["source_time"], price=row["price"], expired=expired,
                                        watch=watch if watch and watch["active"] else None,
                                        position=_declaration(state, "position", row["name"]),
                                        hold=daily.get(signal) if mode == "daily" else holds.get(key),
                                        market_value=None, pnl=None, pnl_pct=None, weight_pct=None))
        _values(result["items"])
        if not demo and any(item["mode"] == "daily" and item["position"]
                            and item["position"]["status"] != "closed" for item in result["items"]):
            from .holding_session import holding_view
            from .session_store import session_at
            session = session_at(con, now, False)
            view = holding_view(result["items"], session, now)
            if session and session.get("unavailable"):
                view["unavailable"] = session["unavailable"]
            view["live"] = (session or {}).get("mode") == "intraday"
            result["intraday"] = view
        alerts.sort(key=lambda a: parse_timestamp(a["known_at"]), reverse=True)
        return result
