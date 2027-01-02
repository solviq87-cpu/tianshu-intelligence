"""Local intraday snapshots. Only the inspected projection can leave this module."""

from contextlib import nullcontext
from datetime import datetime, time
from decimal import Decimal
from hashlib import sha256
from math import ceil
from threading import Lock
from typing import NamedTuple
import json

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _exchange_close, _independent_exchange
from .journal import _transaction, _utc, daily_deadline
from .facts import _canonical, _check, _fingerprint, traded_scope
from .movement import focus_timeline
from .morning_market import morning_cutoff, overseas_pairs
from .session import (_EVENTS, _reading, analyze_session, _already_tracked, _analyze, _focus_exited, _source,
                      _priority, _refresh)
from .session_receipt import _decode, _freeze, _Resume, _risk_history, last_refresh


def _exists(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='captures'").fetchone()


def check_sessions(con):
    if _exists(con):
        from .session_selection import check_screens
        check_screens(con, _decode)


def _other_quotes(con, snapshot, permit, through):
    """Compare only overlapping live securities. Each batch is cumulative.

    A different batch can veto a late or contradictory tick, never supply a
    missing price, a screen input, a clock measurement or an alert sample.
    """
    if snapshot["mode"] != "intraday":
        return {}
    day, batch = snapshot["trade_date"], snapshot["batch_id"]
    current = permit["master"]
    history = {}
    for record in con.execute("""SELECT c.* FROM captures c JOIN (
            SELECT batch_id,max(as_of) AS as_of FROM captures
            WHERE mode='intraday' AND trade_date=? AND batch_id<>? AND as_of<=?
            GROUP BY batch_id
        ) USING(batch_id,as_of) WHERE c.mode='intraday' AND c.trade_date=?""",
                              (day, batch, _utc(through), day)):
        earlier, rights = _decode(record)
        master = rights["master"]
        authorized_until = parse_timestamp(rights["valid_until"])
        sources = set(rights["sources"])
        cutoff = parse_timestamp(earlier["as_of"])
        overlap = master["securities"].keys() & current["securities"].keys()
        for key in overlap:
            old, new = master["securities"][key], current["securities"][key]
            entry = history.setdefault(key, dict(latest=None, quotes=[], opening=set(), conflict=False))
            if old != new and parse_timestamp(master["known_at"]) >= parse_timestamp(current["known_at"]):
                entry["conflict"] = True
        for packet in earlier["observations"]:
            key = packet["entity_id"]
            if key not in overlap or not packet["payload"] or packet["payload"]["kind"] in _EVENTS:
                continue
            entry = history[key]
            at = parse_timestamp(packet["source_time"])
            if packet["payload"]["kind"] == "matched":
                entry["opening"].add(packet["payload"]["price_cny_unadjusted"]
                                     if through < authorized_until else None)
            if entry["latest"] and at < entry["latest"]:
                continue
            if at != entry["latest"]:
                entry.update(latest=at, quotes=[], blocked=False)
            if through >= authorized_until:
                # Keep only the high-water mark. Expiry must not revive an older price.
                entry["blocked"] = True
                continue
            stock = master["securities"][key]
            reading = _reading(packet, stock, day, earlier["batch_id"], "intraday", sources, cutoff)
            comparable = (stock == current["securities"][key]
                          and rights["calendar"]["rules_version"] == permit["calendar"]["rules_version"])
            entry["quotes"].append((reading, authorized_until, comparable))
    return history


def ingest_session(db, snapshot, permit, now, *, demo=False, on_commit=None, guarded=False, required_bytes=None):
    _check(isinstance(snapshot, dict) and (snapshot.get("mode") == "synthetic") == demo,
           "盘中样例与私有观测必须分开")
    view = analyze_session(snapshot, permit, now)
    if guarded:
        from .batch import batch_guard
        with batch_guard(db, "session", snapshot, now, permit=permit, required_bytes=required_bytes):
            return _persist(db, snapshot, permit, view, now, on_commit)
    return _persist(db, snapshot, permit, view, now, on_commit)


def _persist(db, snapshot, permit, view, now, on_commit, *, connection=None, append_to=None, on_append=None):
    scope = view["mode"], view["trade_date"], view["batch_id"]
    cutoff = _utc(view["as_of"])
    frozen = (_freeze(snapshot, permit, append_to[2]) if append_to is not None
              else _canonical([snapshot, permit]))
    digest = sha256(frozen.encode()).hexdigest()
    db.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (_transaction(db, now) if connection is None else nullcontext((connection, None))) as (con, _):
        con.execute("""CREATE TABLE IF NOT EXISTS captures(
            mode TEXT, trade_date TEXT, batch_id TEXT, as_of TEXT,
            digest TEXT NOT NULL, frozen TEXT NOT NULL,
            PRIMARY KEY(mode,trade_date,batch_id,as_of))""")
        if view["mode"] == "intraday":
            _check(_clock_progress(con, _utc(now)), "本机时间发生回拨，暂不接收盘中续批")
        prev = con.execute("""SELECT * FROM captures WHERE mode=? AND trade_date=? AND batch_id=?
                              ORDER BY as_of DESC LIMIT 1""", scope).fetchone()
        if append_to is not None:
            # A single refresh owns its decoded parent and appends only new
            # receipts. Check both the DB bytes and the exact retained objects.
            prior, anchor, _ = append_to
            old, new = prior["observations"], snapshot["observations"]
            _check(prev and prev[3] == _utc(prior["as_of"]) and cutoff > prev[3]
                   and prev[4] == anchor == sha256(prev[5].encode()).hexdigest()
                   and all(prior.get(k) is snapshot.get(k) for k in
                           ("focus", "suspected", "clock_samples", "mode", "trade_date", "batch_id"))
                   and len(new) >= len(old) and all(a is b for a, b in zip(old, new)),
                   "续批原件已变更或回包链不完整")
        elif prev:
            same = con.execute("""SELECT * FROM captures WHERE mode=? AND trade_date=?
                                  AND batch_id=? AND as_of=?""", (*scope, cutoff)).fetchone()
            if same:
                _decode(same)
                _check(same[4] == digest, "相同盘中批次时刻已有不同原件")
                return False
            prior, rights = _decode(prev)
            _check(cutoff > prev[3], "拒绝用较早盘中批次覆盖新记录")
            _check(rights.get("signal_policy") == permit.get("signal_policy"),
                   "同批不能事后补设、改写或删除盘中触发与失效依据")
            # A new capture is cumulative. A missing response cannot delete a
            # previous conflict, a halt or the reason for leaving a focus list.
            _check(set(map(_fingerprint, prior["observations"])) <=
                   set(map(_fingerprint, snapshot["observations"])), "盘中续批缺少先前回包或事件链")
            _check(set(prior.get("focus", [])) == set(snapshot.get("focus", [])),
                   "起始重点名单改变，后续调整须提供带时点的事件")
            prior_times = prior.get("clock_samples", [])
            _check(snapshot.get("clock_samples", [])[:len(prior_times)] == prior_times
                   and ("clock_policy" not in rights or rights["clock_policy"] == permit.get("clock_policy")),
                   "同批不能删除或改写校时记录和已确认的容差")
            if "market_roster" in rights and permit.get("market_roster") != rights["market_roster"]:
                revised = permit.get("market_roster")
                _check(revised and revised["scope"] == rights["market_roster"]["scope"]
                       and parse_timestamp(revised["known_at"]) > parse_timestamp(rights["market_roster"]["known_at"]),
                       "独立名册修订须保留范围并有更新依据")
            for entity, stock in rights["master"]["securities"].items():
                new = permit["master"]["securities"].get(entity)
                _check(new and all(stock[k] == new[k] for k in ("name", "sector", "reference_close_cny")),
                       "盘中续批证券、板块或前收不一致")
                if new != stock:
                    _check(parse_timestamp(permit["master"]["known_at"]) >
                           parse_timestamp(rights["master"]["known_at"]), "名册更正须有更新的时点")
        if view["mode"] == "intraday":
            last = con.execute("SELECT max(as_of) FROM captures WHERE mode='intraday' AND trade_date=?",
                               (scope[1],)).fetchone()[0]
            if "overseas" in snapshot:
                _check(not last and now <= morning_cutoff(scope[1]),
                       "外围原件仅限当日首批且须在北京时间 09:10 前实际入库，不能跨批补录或修订")
            _check(not last or cutoff >= last, "拒绝用较早盘中批次覆盖新记录")
            history = _other_quotes(con, snapshot, permit, now)
            if history:
                view = analyze_session(snapshot, permit, now, history=history)
        con.execute("INSERT INTO captures VALUES(?,?,?,?,?,?)",
                    (*scope, cutoff, digest, frozen))
        screen = None
        if "screen" in snapshot:
            from .session_selection import capture_screen
            screen = capture_screen(con, snapshot, permit, view, now, digest)
        if view["mode"] == "intraday":
            from .session_selection import update_signals
            update_signals(con, snapshot, permit, view, screen, now, digest)
            from .watch import capture_watch
            capture_watch(con, view, now, digest)
        if on_commit is not None:
            on_commit(con)
        if on_append is not None:
            on_append(con, digest)
    return digest if append_to is not None else True


def _closing_limits(row, stock, native=None):
    bar = (native or {}).get("bar", {}) | row.get("bar", {})
    return all(field not in bar or limit not in stock or Decimal(bar[field]) == stock[limit]
               for field, limit in (("upper_limit", "limit_up_cny"), ("lower_limit", "limit_down_cny")))


def _board_evidence(run, keys):
    """Read verified components only for actual closing boards. Never infer post-close trades."""
    if not keys or not run.get("frozen_inputs"):
        return {}
    reference, data = json.loads(run["frozen_inputs"], parse_float=Decimal)
    result = {ev["entity_id"]: ev["amount_parts"] for ev in data["evidence"]
              if ev["entity_id"] in keys and "amount_parts" in ev}
    # Only original exchange components verified with this exact daily run
    # can supply an independent auction amount. A quote time alone cannot.
    checks = reference.get("benchmark", {}).get("exchange_rows", {})
    for key in keys & checks.keys():
        result[key] = _independent_exchange(reference, run["trade_date"], key)
    for original in data["observations"]:
        key = original["entity_id"]
        if key in keys and "raw_close" in original:
            result[key] = _exchange_close(original)[1]
    return result


def _board_amount(row, source_time, evidence):
    if row["amount"] is None:
        return None
    at = parse_timestamp(source_time).astimezone(CHINA)
    if (at.date().isoformat() < "2026-07-06" and not evidence
            and row["entity_id"].startswith(("SH:stock:60", "SZ:stock:00"))):
        return Decimal(row["amount"])
    # Neither a local receipt time nor the close price establishes cash scope.
    if at != at.replace(hour=15, minute=0, second=0, microsecond=0):
        return None
    if evidence:
        return evidence.get("auction_cny")
    # Only a contemporaneous bar and matching quote can establish the
    # original 15:00 window. Never borrow its time for later full-day figures.
    stamp = row.get("bar", {}).get("source_time")
    if stamp and parse_timestamp(stamp) == parse_timestamp(row["source_time"]) == at:
        return Decimal(row["amount"])
    return None


def capture_closing(con, db, run, now, *, packet, received, upstream, permit):
    """Join the optional final prints to the cumulative tape in the daily transaction."""
    day, batch = run["trade_date"], run["batch_id"]
    cutoff = parse_timestamp(run["as_of"])
    calendar, master, items = (packet[k] for k in ("calendar", "master", "observations"))
    _check(run["mode"] == permit["mode"] == "daily" and con.in_transaction
           and packet.keys() == {"calendar", "master", "observations"}
           and isinstance(items, list) and items and received <= cutoff <= now
           and calendar["phase"] == "收盘及盘后" and calendar["ordinary_session"] is True
           and all(calendar[k] == value for k, value in permit["calendar"].items())
           and master["source"] == permit["master"]["source"]
           and master["trade_date"] == day, "收盘原件与本次交易日历不符")
    rows = {row["entity_id"]: row for row in run["rows"]}
    daily = permit["master"]["securities"]
    stocks = master["securities"]
    _check(stocks.keys() >= daily.keys() and traded_scope(permit["master"]).keys() == rows.keys(),
           "收盘名册缺少本批证券")
    for key in daily.keys() - rows.keys():
        _check(not stocks[key]["tradable"]
               and (daily[key]["trade_status"] != "suspended" or stocks[key]["trade_status"] == "suspended")
               and all(stocks[key][k] == daily[key][k] for k in ("name", "sector", "is_st")),
               "未交易证券与收盘名册矛盾")
    rights = dict(permit, mode="intraday", calendar=calendar, master=master)
    data = dict(mode="intraday", trade_date=day, batch_id=batch, observations=[])
    if _exists(con):
        record = con.execute("""SELECT * FROM captures WHERE mode='intraday' AND trade_date=?
                                ORDER BY as_of DESC, rowid DESC LIMIT 1""", (day,)).fetchone()
        if record:
            data, old = _decode(record)
            _check(data["batch_id"] == batch and parse_timestamp(data["as_of"]) < received
                   and old["calendar"]["rules_version"] == calendar["rules_version"]
                   and all(old[k] == rights[k] for k in rights if k not in ("calendar", "master"))
                   and parse_timestamp(old["master"]["known_at"]) <= parse_timestamp(master["known_at"]),
                   "当日盘中批次、规则、许可或名册时序不一致")
            for key in ("market_roster", "clock_policy", "signal_policy"):
                if key in old:
                    rights[key] = old[key]
            data.pop("screen", None)
            data.pop("overseas", None)
    data["as_of"] = _utc(received)
    evidence = _board_evidence(run, {item["entity_id"] for item in items if "board" in item["payload"]})
    for key, row in rows.items():
        stock = stocks[key]
        _check(stock["trade_status"] == "active" and stock["reference_close_cny"] == Decimal(row["prior"])
               and all(stock[k] == daily[key][k] for k in ("name", "sector", "is_st", "tradable")),
               "收盘证券身份、交易状态或适用前收冲突")
        _check(_closing_limits(row, stock, evidence.get(key)), "收盘适用限价冲突")
    seen = set()
    for item in items:
        key, p = item["entity_id"], item["payload"]
        _check(key in rows and key not in seen and "received_time" not in item and item["quality"] == "available"
               and item["source"] == calendar["source"] and p["upstream"] == upstream
               and p["kind"] == "close" and p["price_cny_unadjusted"] == Decimal(rows[key]["price"])
               and parse_timestamp(p["valid_until"]) > cutoff, "收盘来源、价格、时效或封板记录冲突")
        if "board" in p:
            amount = _board_amount(rows[key], item["source_time"], evidence.get(key))
            _check(amount is None or p["board"]["amount_cny"] == amount, "封板同口径成交额不符")
        seen.add(key)
        data["observations"].append(dict(item, received_time=_utc(received)))
    view = analyze_session(data, rights, now, decision_time=cutoff)
    _check(all(row["status"] != "冲突" for row in view["rows"] if row["entity_id"] in seen),
           "收盘观测与已有行情冲突")
    _persist(db, data, rights, view, now, None, connection=con)


def _research_frames(con, run, view):
    """Bind original intraday snapshots for closing research, never for a live order.

    Use one fixed observation point per phase (the last capture in the
    window), not the day's best result. Recheck identity, clock and other
    batches at that point. A later receipt cannot complete the old frame.
    """
    day, batch, mode = view["trade_date"], view["batch_id"], view["mode"]
    through = parse_timestamp(run["as_of"])
    current = {r["entity_id"]: r for r in view["rows"]}
    for kind, first, end in (("matched", "09:25:00", "09:26:15"), ("trade", "14:45:00", "14:57:00")):
        start = parse_timestamp(day + "T" + first + "+08:00")
        stop = parse_timestamp(day + "T" + end + "+08:00")
        record = con.execute("""SELECT * FROM captures WHERE mode=? AND trade_date=? AND batch_id=?
                                AND as_of>=? AND as_of<? AND as_of<=? ORDER BY as_of DESC LIMIT 1""",
                             (mode, day, batch, _utc(start), _utc(stop), _utc(through))).fetchone()
        if not record:
            continue
        snapshot, permit = _decode(record)
        at = parse_timestamp(snapshot["as_of"])
        if (parse_timestamp(permit["valid_until"]) <= through
                or permit["calendar"]["rules_version"] != view["rules_version"]):
            continue
        frame = analyze_session(snapshot, permit, at, history=_other_quotes(con, snapshot, permit, at))
        eligible = {}
        for row in frame["rows"]:
            closed = current.get(row["entity_id"])
            if (not closed or row["status"] != "观察" or row.get("kind") != kind or not row["fresh"]
                    or mode == "intraday" and not row["timely"]
                    or (row["name"], row["sector"]) != (closed["name"], closed["sector"])
                    or Decimal(row["prior"]) != Decimal(closed["prior"])):
                continue
            source = parse_timestamp(row["source_time"])
            if source < start or (kind == "matched" and source.astimezone(CHINA).minute != 25):
                continue
            if kind == "matched":
                original = closed["auction"].get("matched")
                if not original or Decimal(original["price"]) != Decimal(row["price"]):
                    continue
            eligible[row["entity_id"]] = row
        if not eligible:
            continue
        # Only the selected receipt can supply a positive price range. Other
        # batches may veto it but cannot supply any missing field.
        for packet in reversed(snapshot["observations"]):
            key = packet["entity_id"]
            row = eligible.get(key)
            if not row or packet["source_time"] != row["source_time"] or _fingerprint(packet) != row["observation_id"]:
                continue
            del eligible[key]
            observation = dict(at=at, source=parse_timestamp(row["source_time"]), price=Decimal(row["price"]))
            if kind == "trade":
                detail = packet["payload"].get("trade_detail") or {}
                if not detail.get("high_cny") or not detail.get("low_cny"):
                    continue
                observation.update(high=detail["high_cny"], low=detail["low_cny"])
            current[key].setdefault("_research_frames", {})[kind] = observation
            if not eligible:
                break


def session_for_run(con, run):
    """The most recent matching decision-time capture, never a later correction."""
    if not _exists(con):
        return None
    mode = "intraday" if run["mode"] == "daily" else run["mode"]
    cutoff = parse_timestamp(run["as_of"])
    record = con.execute("""SELECT * FROM captures WHERE mode=? AND trade_date=? AND batch_id=?
                            AND as_of<=? ORDER BY as_of DESC LIMIT 1""",
                         (mode, run["trade_date"], run["batch_id"], _utc(cutoff))).fetchone()
    if not record:
        return None
    data, rights = _decode(record)
    if parse_timestamp(rights["valid_until"]) <= cutoff:
        return None
    view = analyze_session(data, rights, cutoff, decision_time=cutoff,
                           history=_other_quotes(con, data, rights, cutoff))
    # A close can also arrive on the ordinary tape, before the day bar is
    # available. Quarantine only its projection, before every close consumer.
    daily = {row["entity_id"]: row for row in run.get("rows", ())}
    evidence = _board_evidence(run, {r["entity_id"] for r in view["rows"]
                                     if r.get("kind") == "close" and "amount_cny" in r["relay"]})
    for item in view["rows"]:
        key = item["entity_id"]
        if key not in daily or item.get("kind") != "close" or item["price"] is None:
            continue
        row, board = daily[key], item["relay"]
        if (Decimal(item["price"]) != Decimal(row["price"])
                or not _closing_limits(row, rights["master"]["securities"][key], evidence.get(key))):
            view["coverage"]["available"] -= 1
            view["coverage"]["fresh"] -= int(item["fresh"])
            view["coverage"]["conflict"] += 1
            item.update(status="冲突", price=None, pct=None, relay={}, fresh=False)
            item["reasons"].append("收盘价格或适用限价与日线不符")
        elif "amount_cny" in board:
            amount = _board_amount(row, item["source_time"], evidence.get(key))
            if amount is None:
                item.update(status="成交额待核", relay={})
                item["reasons"].append("缺少同口径封板成交额依据")
            elif amount != Decimal(board["amount_cny"]):
                item.update(status="冲突", relay={})
                view["coverage"]["conflict"] += 1
                item["reasons"].append("封板同口径成交额不符")
            elif amount != Decimal(row["amount"]):
                # Local projection only. Keep the original board and full-day amounts intact.
                item["_auction_cny"] = str(amount)
    from .session_selection import apply_screens
    apply_screens(con, view, cutoff)
    if run.get("frozen_inputs"):
        _research_frames(con, run, view)
    view["mode"] = run["mode"]
    return view


def _clock_progress(con, instant):
    # Ingestion and display share a high-water mark, even before the first read.
    con.execute("CREATE TABLE IF NOT EXISTS capture_clock(id INTEGER PRIMARY KEY, seen TEXT)")
    con.execute("""INSERT INTO capture_clock VALUES(1,?)
                   ON CONFLICT(id) DO UPDATE SET seen=max(seen,excluded.seen)""", (instant,))
    return con.execute("SELECT seen FROM capture_clock").fetchone()[0] == instant


def session_scope(record):
    mode = "intraday" if record["mode"] == "daily" else record["mode"]
    return _fingerprint([mode, record["trade_date"], record["batch_id"]])


def public_session(db, now, demo):
    if not db.exists():
        return None
    with _transaction(db, now) as (con, _):
        return session_at(con, now, demo)


def _current(con, now, demo):
    instant = _utc(now)
    if not _exists(con):
        return None
    return con.execute("""SELECT * FROM captures WHERE rowid=(
                            SELECT rowid FROM captures WHERE (mode='synthetic')=? AND as_of<=?
                            ORDER BY (mode='intraday' AND trade_date=?) DESC, as_of DESC,
                                     mode='intraday' DESC, rowid DESC LIMIT 1)""",
                         (demo, instant, now.astimezone(CHINA).date().isoformat())).fetchone()


def _morning(con, now, memo):
    """Reconstruct the 09:10 information set for an explicit mainland session."""
    from .events import events_for_connection, _has_events
    from .facts import _previous, _scheduled_closure
    from .journal import _checked_runs
    from .review import _records, _exists as has_reviews

    local = now.astimezone(CHINA)
    day = local.date().isoformat()
    cutoff = morning_cutoff(day)
    if (local.time() >= time(15) or _scheduled_closure(local.date())
            or not has_reviews(con)):
        return None
    prior = _previous(day)
    ids = con.execute("""SELECT r.id,c.digest FROM runs r LEFT JOIN close_reviews c ON c.run_id=r.id
                         WHERE r.mode='daily' AND r.trade_date=? LIMIT 2""", (prior,)).fetchall()
    if len(ids) != 1 or not ids[0][1]:
        return None
    if local < cutoff:
        return None, cutoff
    # A read of the current tape must not reparse a full daily universe on
    # every tick. Only cache the prior inputs, never today's terminal risk.
    revision = con.execute("""SELECT rowid,digest FROM news_events WHERE mode='daily' AND imported_at<=?
                              ORDER BY rowid DESC LIMIT 1""", (_utc(cutoff),)).fetchone() if _has_events(con) else None
    opening = con.execute("""SELECT rowid,digest FROM captures WHERE mode='intraday'
                             AND trade_date=? AND as_of<=? ORDER BY rowid LIMIT 1""",
                          (day, _utc(cutoff))).fetchone() if _exists(con) else None
    key = day, ids[0], revision, opening
    if key in memo:
        report, until = memo[key]
        return (report, until) if local < until else None
    memo.clear()
    record = next(_records(con, ids[0][0]), None)
    if not record:
        return None
    _, review = record
    if (not review.get("linkage") or review["state"] != "已冻结" or review.get("next_date") != day or not review.get("captured_at")
            or review["captured_at"] > _utc(cutoff)):
        memo[key] = None, cutoff
        return None
    run, = _checked_runs(con, ids[0][0])
    if not run.get("authorization_until"):
        return None
    link = review["linkage"]
    until = min(parse_timestamp(run["authorization_until"]),
                parse_timestamp(link.get("focus_until", run["authorization_until"])),
                datetime.combine(local.date(), time(15), CHINA))
    if local >= until:
        return None
    start = parse_timestamp(prior+"T15:00:00+08:00")
    events, holds = [], {}
    for item in events_for_connection(con, cutoff, False):
        if item["mode"] != "daily" or not item["current"] or item["trade_date"] > prior:
            continue
        entity = item["entity_id"]
        if item["hold"] and holds.get(entity) != "block":
            holds[entity] = item["hold"]
        known = max(parse_timestamp(item[k]) for k in ("known_at", "imported_at"))
        if (start < known <= cutoff and item["kind"] == "official" and
                (item["importance"] == "major" or item["action"] != "publish" or item["hold"])):
            events.append({k: item[k] for k in ("entity_id", "title", "category", "action", "published_at",
                                               "known_at", "imported_at", "hold")})
    watch = []
    for row in review["rows"]:
        entity = row["entity_id"]
        trend = row.get("trend_watch")
        if not (row["candidate"] or entity in link["focus"] or trend and trend["until"] > _utc(cutoff)):
            continue
        blocked = (row.get("risk_stop") or row.get("sector_warnings") or row["status"] == "blocked"
                   or any(state != "clear" for _, state, _ in row["risk"]))
        watch.append(dict(entity_id=entity, name=row["name"], sector=row["sector"], price=row["price"],
                          plan=row["plan"], candidate=row["candidate"], hold=holds.get(entity),
                          risk=bool(blocked), signal_id=row["signal_id"]))
    market = link["market"]
    report = dict(day=day, previous=prior, cutoff=cutoff.isoformat(), events=events, watch=watch,
                  regime=(review.get("regime") or {}).get("regime"),
                  market={k: market.get(k) for k in ("trend_name", "trend_pct", "up_pct", "profit_pct")},
                  sectors=[{k: s[k] for k in ("name", "leadership", "leadership_basis", "mainline_conflict",
                                              "net_cny", "relative_pct")} for s in link["sectors"]])
    if opening:
        original, rights = _decode(con.execute("SELECT * FROM captures WHERE rowid=?", (opening[0],)).fetchone())
        if "overseas" in original:
            grant = rights["overseas"]
            report["_overseas"] = dict(scope=session_scope(original), until=parse_timestamp(grant["valid_until"]),
                                       sources={grant[k] for k in ("source", "upstream", "calendar_source")},
                                       facts=overseas_pairs(original, rights, _source))
    memo[key] = report, until
    return report, until


def _attach_morning(con, now, view, plan, active):
    from .events import event_holds
    if not plan or (view and view.get("mode") in ("historical", "synthetic")):
        return view
    report, until = plan
    if report is None:
        result = view or {"unavailable": "北京时间 09:10 再核对盘前依据。"}
        delay = max(1, ceil((until-now).total_seconds()*1000))
        result["refresh_after_ms"] = min(delay, result.get("refresh_after_ms", delay))
        return result
    if (now >= until or now.astimezone(CHINA).date().isoformat() != report["day"] or
            view and view.get("trade_date", report["day"]) != report["day"]):
        return view
    if not _clock_progress(con, _utc(now)):
        return {"unavailable": "本机时间发生回拨，请校准时钟再读取盘前预案。"}
    holds = event_holds(con, now) if report["watch"] else {}
    live = {r["entity_id"]: r for r in (view or {}).get("rows", [])}
    watch = [{k: v for k, v in item.items() if k != "signal_id"} |
             {"current_hold": holds.get(item["signal_id"])} for item in report["watch"]]
    for item in watch:
        row = live.get(item["entity_id"])
        if row:
            item["aligned"] = (row["name"] == item["name"] and row["sector"] == item["sector"]
                               and Decimal(row["prior"]) == Decimal(item["price"]))
    result = view or {"unavailable": "尚无今日盘中观测，先核对盘前预案。"}
    result["morning"] = dict(report, watch=watch, checked_at=now.isoformat())
    foreign = result["morning"].pop("_overseas", None)
    if (foreign and active and result.get("session_scope") == foreign["scope"] and now < foreign["until"]
            and foreign["sources"] <= set(active["sources"])):
        until = min(until, foreign["until"], parse_timestamp(active["valid_until"]))
        result["morning"]["overseas"] = dict(foreign["facts"], display_until=_utc(until))
    remaining = ceil((until-now).total_seconds()*1000)
    result["refresh_after_ms"] = min(remaining, result.get("refresh_after_ms", remaining))
    return result


def session_reader(db, demo, clock):
    """Create one short-lived cache for the local service. Never cache a verdict."""
    from .batch import _read
    lock, cache = Lock(), _Resume()
    morning = {}

    def read():
        with lock:
            if not db.exists():
                return None
            now = clock()
            # Parse large histories without holding the writer lock. The
            # authoritative transaction below reselects the latest capture,
            # checks its full digest and recomputes at the new decision clock.
            if not demo:
                with _read(db) as con:
                    initial = _current(con, now, demo)
                if initial and initial[0] == "intraday" and initial[:5] != cache.index:
                    data, rights = cache.read(initial, viewer=True)
                    if (now < parse_timestamp(rights["valid_until"])
                            and data["trade_date"] == now.astimezone(CHINA).date().isoformat()):
                        _analyze(data, rights, now, cache=cache)
                del initial
            checked = clock()
            _check(checked >= now, "盘中回读时钟回拨")
            with _transaction(db, checked) as (con, _):
                plan = None if demo else _morning(con, checked, morning)
                locked = clock()
                _check(locked >= checked, "盘中回读时钟回拨")
                view = session_at(con, locked, demo, cache=cache)
                active = cache.permit if view and view.get("mode") == "intraday" else None
                return _attach_morning(con, locked, view, plan, active)
    return read


def _tracked(con, now, stocks):
    """Read confirmed revisions only to prioritize an already authorized symbol."""
    from .positions import _active, _declarations, _present, _state
    if not _present(con):
        return set()
    changes = {}
    for item, _ in _declarations(con, daily=True):
        key = item["entity_id"]
        if key in stocks:
            changes.setdefault(key, []).append(item)
    at = _utc(now)
    return {key for key, history in changes.items() if _active(_state(history, at, stocks[key]["name"]))}


class _Priorities(NamedTuple):
    tracked: set
    sectors: set
    risks: dict
    holds: dict
    watch_until: datetime | None
    trends: dict
    personal: frozenset = frozenset()


def _priorities(con, now, permit, *, viewer=False):
    """Only the current licensed roster can receive an existing focus slot."""
    from .review import session_watches
    from .session_selection import _holds
    stocks = permit["master"]["securities"]
    risks, _ = _risk_history(con, permit, _utc(now))
    holds = {} if viewer else _holds(con, permit, now)
    sectors, until, trends = session_watches(con, now, stocks)
    from .research_watch import licensed
    database = next((p for _, name, p in con.execute("PRAGMA database_list") if name == "main"), None)
    personal = frozenset(licensed(database, stocks)) if database else frozenset()
    return _Priorities(_tracked(con, now, stocks), sectors, risks, holds, until, trends, personal)


def _apply_priorities(rows, priorities, now):
    tracked, sectors, risks, holds, until = priorities[:5]
    trends = getattr(priorities, "trends", {})
    changed = False
    for row in rows:
        entity = row["entity_id"]
        inferred = row.pop("sector_watch", False)
        personal = row.pop("personal_watch", False)
        if row.pop("trend_watch", None) or inferred or personal:
            # Recheck only an inferred priority. Manual focus, positions and
            # active moves keep their own right to refresh a risky security.
            row.pop("priority", None)
            changed = True
        paused = (entity in risks or entity in holds or row.get("event_hold")
                  or row["status"] in ("暂停", "冲突", "风险拦截")
                  or _focus_exited(row))
        if entity in tracked:
            row["priority"] = True
        elif entity in getattr(priorities, "personal", ()):
            row["personal_watch"] = row["priority"] = True
        elif not paused and until and now < until and not _already_tracked(row):
            if entity in sectors:
                row["sector_watch"] = row["priority"] = True
            if entity in trends and now < parse_timestamp(trends[entity]["until"]):
                row["trend_watch"] = trends[entity]["pools"]
                row["priority"] = True
        # The screen may already have stripped a deferred check. Rebuild the
        # displayed plan too, including after a manual capture with no log.
        if row.get("priority") or paused and (row.get("level_watch") or row.get("risk_stop")):
            # A registered level can shorten an existing slot only by permission.
            # A later risk still withdraws it without erasing a personal watch.
            if paused or not row.get("level_watch", {}).get("priority_seconds"):
                row.pop("level_watch", None)
            changed = True
    return changed


def session_at(con, now, demo, *, cache=None):
    """Use the caller's transaction for a consistent current projection."""
    record = _current(con, now, demo)
    if record is None:
        return None
    instant = _utc(now)
    if record[0] != "intraday":
        cache = None
    data, rights = cache.read(record, viewer=True) if cache else _decode(record)
    if data["mode"] == "intraday":
        if not _clock_progress(con, instant):
            return {"unavailable": "本机时间发生回拨，请校准时钟再读取盘中观测。"}
        if data["trade_date"] != now.astimezone(CHINA).date().isoformat():
            return {"unavailable": "上一交易日盘中观测已过期，请导入当日原件。"}
    basic, schedule, hints, progress = {}, {}, {}, {}
    last = last_refresh(con, record, rights, now, basic=basic, schedule=schedule, hints=hints, progress=progress)
    until = parse_timestamp(rights["valid_until"])
    if now >= until:
        return {"unavailable": "该批本地分析授权已到期，请核实续期后再用。"}
    result = _analyze(data, rights, now, history=_other_quotes(con, data, rights, now), cache=cache)
    result["checked_at"] = now.isoformat() if data["mode"] == "intraday" else result["as_of"]
    result["last_refresh"] = last
    from .session_selection import apply_screens
    apply_screens(con, result, now if data["mode"] == "intraday" else parse_timestamp(result["as_of"]))
    priorities = _priorities(con, now, rights, viewer=True) if data["mode"] == "intraday" else None
    changed = priorities is not None and _apply_priorities(result["rows"], priorities, now)
    if changed or basic or schedule:
        budget = data.get("refresh")
        result["refresh"] = _refresh(result["rows"], budget | schedule if budget else budget,
                                     now, basic=basic, timed=bool(last and last.get("timed_priority")), progress=progress)
    # An aggregate display is never a market denominator or a risk clearance.
    if "changedist" in hints:
        result["distribution_hint"] = {k: v for k, v in hints.pop("changedist").items() if k != "origin"}
    if basic or hints:
        # Display hints have no source clock. Never place them into price,
        # freshness, event evidence, screen evaluation, or a holding value.
        from .evidence import _source
        visible = 0
        for row in result["rows"]:
            hint = basic.get(row["entity_id"])
            if not hint or now >= parse_timestamp(hint["display_until"]):
                hint = hints.get(row["entity_id"]) if _priority(row) else None
            if (hint and row["status"] == "缺失" and not row.get("previous_quote")
                    and hint["name"] == row["name"] and Decimal(hint["reference"]) == Decimal(row["prior"])
                    and parse_timestamp(hint["received_time"]) <= now < parse_timestamp(hint["display_until"])):
                row["basic"] = {k: str(v) for k, v in hint.items()
                                if k not in ("entity_id", "name", "origin", "source")}
                row["basic"]["source"] = _source(hint["source"])
                visible += 1
        result["coverage"]["untimed"] = visible
    result["session_scope"] = session_scope(result)
    result.pop("batch_id")
    checked = parse_timestamp(result["checked_at"])
    for row in result["rows"]:
        row.pop("trade_detail", None)
        if priorities and (row.get("trend_watch") or row.get("sector_watch")):
            # An inferred watch can depend on an earlier, shorter daily grant.
            until = min(until, priorities.watch_until)
            if row.get("trend_watch"):
                until = min(until, parse_timestamp(priorities.trends[row["entity_id"]]["until"]))
        if row["events"]:
            for event, state in focus_timeline(row["events"], checked):
                event["focus_state"] = state
                if state == "跟踪中":
                    until = min(until, parse_timestamp(event["valid_until"]))
        for detail in (row, *row["events"], row["auction"].get("indicative", {}), row["auction"].get("matched", {})):
            detail.pop("observation_id", None)
    if priorities:
        # Keep any earlier signal deadline, even in the absence of a watch.
        remaining = ceil((daily_deadline(data["trade_date"], until) - now).total_seconds() * 1000)
        result["refresh_after_ms"] = min(result.get("refresh_after_ms", remaining), remaining)
    return result
