"""Append-only event evidence attached to a frozen signal. No network access."""

import json
import re
from urllib.parse import urlsplit

from contracts.observation import parse_timestamp
from tools.verify_daily import normalized_id
from .notice_log import change_reference
from .journal import _checked_runs, _transaction, _utc
from .facts import _canonical, _decision_sources, _fingerprint, _simulated_source

_SCOPE = {"mode", "trade_date", "batch_id"}
_FIELDS = {"event_id", "previous_id", "action", "entity_id", "sector", "source", "kind",
           "title", "url", "published_at", "received_time", "known_at", "category",
           "importance", "impact", "basis", "evidence_ref"}
_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9._-]*")


def _check(condition, reason):
    if not condition:
        raise ValueError(reason)


def _scope(data, permit, now):
    _check(isinstance(data, dict) and data.keys() == _SCOPE | {"events"}
           and isinstance(data["events"], list) and data["events"], "缺少完整的事件批次")
    _check(isinstance(permit, dict) and permit.keys() == _SCOPE | {
        "sources", "official_sources", "local_analysis_and_archive", "valid_until", "evidence_ref"}
        and all(permit[key] == data[key] for key in _SCOPE)
        and permit["local_analysis_and_archive"] is True
        and parse_timestamp(permit["valid_until"]) > now,
        "本地分析和留档授权与事件批次不符或已失效")
    _check(data["mode"] in ("synthetic", "daily", "historical")
           and all(isinstance(data[k], str) for k in _SCOPE), "事件用途、日期或批次无效")
    normalized_id(permit["evidence_ref"])
    for field in ("sources", "official_sources"):
        _check(isinstance(permit[field], list) and all(isinstance(n, str) for n in permit[field]),
               "事件许可来源格式无效")
    _check(set(permit["official_sources"]) <= set(permit["sources"]), "官方来源超出许可范围")


def _document(url):
    # Links are for local attribution only. Never render a request carrying
    # credentials, tokens, a deep link scheme or a private machine address.
    link = urlsplit(url)
    _check(link.scheme in ("http", "https") and link.hostname
           and re.fullmatch(r"(?:[a-z0-9-]+\.)+[a-z]{2,}", link.hostname)
           and link.netloc.casefold() == link.hostname and not link.hostname.endswith(".local")
           and not set("?#\\").intersection(url) and not any(c.isspace() for c in url),
           "事件原文须提供不含账号、参数或片段的公开链接")
    return link.hostname


def _validate(event, permit, now):
    _check(isinstance(event, dict) and event.keys() == _FIELDS, "事件缺少字段或含未核对字段")
    for field in _FIELDS - {"previous_id", "impact"}:
        normalized_id(event[field])
    _check(_ID.fullmatch(event["event_id"]) and (event["previous_id"] is None or
           isinstance(event["previous_id"], str) and _ID.fullmatch(event["previous_id"])),
           "事件编号或前序编号格式无效")
    _check(event["kind"] in ("official", "report", "rumor", "analysis")
           and event["importance"] in ("normal", "major")
           and event["impact"] in ("risk", "unknown", "catalyst", "resolved")
           and event["action"] in ("publish", "correct", "withdraw", "resolve")
           and (event["action"] == "publish") == (event["previous_id"] is None)
           and (event["action"] == "resolve") == (event["impact"] == "resolved")
           and (event["action"] != "withdraw" or event["impact"] == "unknown"),
           "事件类别、重要性、影响或处理动作不符")
    source = event["source"]
    _check(source in permit["sources"] and not set("/?#@").intersection(normalized_id(source))
           and (event["kind"] != "official" or source in permit["official_sources"])
           and (permit["mode"] == "synthetic" or not _simulated_source(source)),
           "事件来源不在获准范围，或不能认定为官方事实")
    host = _document(event["url"])
    if event["kind"] == "official" and permit["mode"] != "synthetic":
        _decision_sources((source, host))
    published, received, known = (parse_timestamp(event[k])
                                  for k in ("published_at", "received_time", "known_at"))
    _check(published <= known <= now and published <= received <= now
           and (permit["mode"] == "historical" or received <= known),
           "事件发布时间、实际接收或首次可知时刻冲突")


def _has_events(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='news_events'").fetchone()


def event_holds(con, now, *, decision_run_id=None):
    """Daily holds for a live read, or only what was known at a run's decision."""
    if not _has_events(con):
        return {}
    instant = _utc(now)
    result = {}
    for signal, hold, imported in con.execute("""
            SELECT current.signal_id,e.hold,e.imported_at FROM news_events e
            JOIN signals original ON original.mode=e.mode AND original.signal_id=e.signal_id
            JOIN signals current ON current.mode=original.mode AND current.entity_id=original.entity_id
                AND current.trade_date>=original.trade_date
            WHERE e.mode='daily' AND (? IS NULL OR (current.run_id=? AND e.imported_at<=?))
            AND NOT EXISTS (
              SELECT 1 FROM news_events n WHERE n.mode=e.mode
              AND n.signal_id=e.signal_id AND n.previous_id=e.event_id
              AND (n.imported_at<=? OR e.imported_at>?))""",
            (decision_run_id, decision_run_id, instant, instant, instant)):
        # Retain the head visible at this instant as well as a later terminal
        # revision after a clock rollback. A future release can neither reopen
        # the opportunity nor weaken a block still in force at this instant.
        if imported > instant and hold != "block":
            hold = "review"
        if hold and result.get(signal) != "block":
            result[signal] = hold
    return result


def _decision(event, previous):
    if event["action"] == "resolve":
        _check(event["kind"] == "official" and previous, "解除须来自原官方来源并指向未解除风险")
        return None
    if previous == "block" or event["kind"] == "official" and event["impact"] == "risk":
        return "block"
    if previous == "review" or event["impact"] in ("unknown", "risk"):
        return "review"
    return None


def _changes(con, signal, event, hold, now, on_change):
    # The news item stays on its original chain. Only an active, independently
    # eligible daily review of that same stock may get a linked version.
    instant = _utc(now)
    targets = con.execute("""SELECT s.signal_id FROM signals original
        JOIN signals s ON s.mode=original.mode AND s.entity_id=original.entity_id
                            AND s.trade_date>=original.trade_date
        JOIN reviews v ON s.id=v.signal JOIN runs r ON r.id=s.run_id
        WHERE original.mode='daily' AND original.signal_id=? AND v.expired=0
        AND r.as_of<=? AND v.expires_at>?""", (signal, instant, instant)).fetchall()
    holds = event_holds(con, now)
    for target, in targets:
        overall = holds.get(target)
        if overall is None:
            change = "recovery"
        elif overall == "review":
            change = "review"
        elif hold == "block":
            change = {"publish": "risk", "correct": "correction", "withdraw": "withdrawal"}[event["action"]]
        else:
            # Clearing one chain cannot announce a recovery over another confirmed risk.
            continue
        on_change(con, target, change, change_reference(target, signal, event), now.isoformat(), now)


def _append(con, data, event, signal, permit, now, on_change):
    mode, key, previous = data["mode"], event["event_id"], event["previous_id"]
    record = _canonical(event)
    document = _fingerprint([event["url"], _utc(event["published_at"])])
    existing = con.execute(
        "SELECT record FROM news_events WHERE mode=? AND signal_id=? AND event_id=?",
        (mode, signal, key)).fetchone()
    if existing:
        _check(existing[0] == record, "同一事件已有不同内容，须明确关联更正")
        return 0

    root, prior = key, None
    if previous is not None:
        found = con.execute("""
            SELECT e.root_id,e.record,e.hold,e.imported_at FROM news_events e
            WHERE mode=? AND signal_id=? AND event_id=? AND NOT EXISTS (
              SELECT 1 FROM news_events n WHERE n.mode=e.mode AND n.signal_id=e.signal_id
              AND n.previous_id=e.event_id)""", (mode, signal, previous)).fetchone()
        _check(found, "事件前序不属于当前信号或已被后续更正")
        root, original, prior, imported = found
        _check(imported <= _utc(now), "时钟回拨，暂缓更正")
        old = json.loads(original)
        _check(old["source"] == event["source"] and old["kind"] == event["kind"]
               and _document(old["url"]) == _document(event["url"])
               and parse_timestamp(event["published_at"]) > parse_timestamp(old["published_at"])
               and parse_timestamp(event["known_at"]) >= parse_timestamp(old["known_at"]),
               "更正来源、原文站点或时序与原链冲突")
        prior_docs = con.execute("SELECT record FROM news_events WHERE mode=? AND signal_id=? AND root_id=?",
                                 (mode, signal, root))
        _check(all(normalized_id(event["evidence_ref"]) != normalized_id(json.loads(row)["evidence_ref"])
                   for row, in prior_docs), "更正或解除必须有新的原始证据")
    # Re-attaching the same document to a later day cannot create another alert.
    duplicate = con.execute("""SELECT 1 FROM news_events e JOIN signals s
        ON e.mode=s.mode AND e.signal_id=s.signal_id
        WHERE e.mode=? AND s.entity_id=? AND e.document=? LIMIT 1""",
        (mode, event["entity_id"], document)).fetchone()
    _check(not duplicate, "同股原文与发布时间重复，请沿用原事件编号")
    hold = _decision(event, prior)
    con.execute("""INSERT INTO news_events(mode,signal_id,event_id,previous_id,root_id,
                    document,imported_at,hold,record,authorization,digest)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (mode, signal, key, previous, root, document, _utc(now), hold, record, _canonical(permit),
                 _fingerprint([mode, signal, root, _utc(now), hold, event, permit])))
    if mode == "daily" and hold:
        from .notice_queue import session_hold
        session_hold(con, now, event["entity_id"], hold,
                     _fingerprint([mode, signal, root, _utc(now), hold, event, permit]), permit["valid_until"])
    if mode == "daily" and on_change and (hold or prior):
        # The original first-known time stays on the event. Only the local
        # association with the signal becomes actionable at import time.
        _changes(con, signal, event, hold, now, on_change)
    return 1


def ingest_events(db, data, permit, now, *, on_change=None):
    """Append an authorized batch atomically, without rewriting any original verdict."""
    _scope(data, permit, now)
    for event in data["events"]:
        _validate(event, permit, now)
    _check(db.exists(), "缺少原始判定留档")
    with _transaction(db, now) as (con, _):
        return _write_events(con, db, data, permit, now, on_change)


def _write_events(con, db, data, permit, now, on_change=None):
    """Write a validated group and all linked review changes in the caller's transaction."""
    if on_change is None:
        from .notice_queue import record_change
        on_change = record_change
    instant = _utc(now)
    found = con.execute("SELECT id FROM runs WHERE mode=? AND trade_date=? AND batch_id=? AND as_of<=?",
                        (data["mode"], data["trade_date"], data["batch_id"], instant)).fetchone()
    _check(found, "事件与原判定的用途、日期、批次或时点不符")
    run, = _checked_runs(con, found[0])
    rows = {row["entity_id"]: row for row in run["rows"]}
    con.execute("""CREATE TABLE IF NOT EXISTS news_events(
        mode TEXT NOT NULL, signal_id TEXT NOT NULL, event_id TEXT NOT NULL,
        previous_id TEXT, root_id TEXT NOT NULL, document TEXT NOT NULL, imported_at TEXT NOT NULL,
        hold TEXT CHECK (hold IN ('block','review')), record TEXT NOT NULL, authorization TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(mode,signal_id,event_id), UNIQUE(mode,signal_id,previous_id),
        FOREIGN KEY(mode,signal_id) REFERENCES signals(mode,signal_id),
        FOREIGN KEY(mode,signal_id,previous_id) REFERENCES news_events(mode,signal_id,event_id))""")
    count = 0
    for event in data["events"]:
        row = rows.get(event["entity_id"])
        _check(row and row["sector"] == event["sector"], "事件与该批次的证券或板块不符")
        inserted = _append(con, data, event, row["signal_id"], permit, now, on_change)
        if inserted and data["mode"] == "daily":
            from .notice_queue import capture_official
            capture_official(con, db, row["signal_id"], event, now)
        count += inserted
    return count


def public_events(db, now, demo):
    """Return the selected archive's timeline without permission or raw evidence references."""
    if not db.exists():
        return []
    with _transaction(db, now) as (con, _):
        return events_for_connection(con, now, demo)


def events_for_connection(con, now, demo):
    instant = _utc(now)
    if not _has_events(con):
        return []
    rows = []
    for mode, day, signal, root, hold, recorded, imported, current in con.execute("""
            SELECT e.mode,s.trade_date,e.signal_id,e.root_id,e.hold,e.record,e.imported_at,
            NOT EXISTS (SELECT 1 FROM news_events n WHERE n.mode=e.mode AND n.signal_id=e.signal_id
                        AND n.previous_id=e.event_id AND n.imported_at<=?)
            FROM news_events e JOIN signals s ON s.mode=e.mode AND s.signal_id=e.signal_id
            WHERE e.imported_at<=? AND (e.mode='synthetic')=? ORDER BY e.rowid DESC""",
            (instant, instant, demo)):
        event = json.loads(recorded)
        _document(event["url"])
        public = {k: event[k] for k in _FIELDS - {"evidence_ref"}}
        rows.append(dict(public, signal_id=signal, mode=mode, trade_date=day,
                         root_id=root, current=bool(current), hold=hold, imported_at=imported))
    return sorted(rows, key=lambda r: parse_timestamp(r["known_at"]), reverse=True)


def check_events(con):
    """Check stored immutable links and permissions on the copied database."""
    if not _has_events(con):
        return
    heads = {}
    for row in con.execute("""SELECT e.mode,e.signal_id,e.event_id,e.previous_id,e.root_id,e.imported_at,
              e.hold,e.document,e.record,e.authorization,e.digest,s.entity_id,s.trade_date,r.batch_id
              FROM news_events e JOIN signals s ON s.mode=e.mode AND s.signal_id=e.signal_id
              JOIN runs r ON s.run_id=r.id ORDER BY e.rowid"""):
        mode, signal, key, previous, root, stamp, hold, doc, record, rights, digest, entity, day, batch = row
        event, permit = json.loads(record), json.loads(rights)
        _check(digest == _fingerprint([mode, signal, root, stamp, hold, event, permit])
               and doc == _fingerprint([event["url"], _utc(event["published_at"])])
               and (event["entity_id"], event["event_id"], event["previous_id"]) == (entity, key, previous)
               and (permit["mode"], permit["trade_date"], permit["batch_id"]) == (mode, day, batch),
               "事件索引、时点或内容已改变")
        ident = mode, signal, root
        last, prior = heads.get(ident, (None, None))
        _check(last == previous and (last is not None or key == root)
               and hold == _decision(event, prior), "事件更正或解除记录存在断链")
        heads[ident] = key, hold


def apply_events(con, runs, now, demo):
    """Overlay ongoing reviews without changing any frozen verdict or price."""
    current, related, holds = {}, {}, event_holds(con, now)
    for item in events_for_connection(con, now, demo):
        if item["current"]:
            current.setdefault((item["mode"], item["signal_id"]), []).append(item)
            if item["mode"] == "daily" and item["hold"]:
                related.setdefault(item["entity_id"], []).append(item)
    for run in runs:
        for row in run["rows"]:
            events = current.get((run["mode"], row["signal_id"]), [])
            if events:
                row["latest_events"] = events
            if run["mode"] != "daily":
                continue
            hold = holds.get(row["signal_id"])
            if hold:
                row["event_hold"] = hold
                older = [e for e in related.get(row["entity_id"], []) if e["trade_date"] < run["trade_date"]]
                row["latest_events"] = events + older
                if row["notification"] == "待审核":
                    row["notification"] = "风险拦截" if hold == "block" else "等待复核"
                if row["status"] == "eligible" or hold == "block" and row["status"] == "observe":
                    row["original_status"] = row["status"]
                    row["status"] = "blocked" if hold == "block" else "observe"
