"""Incremental, private association of authorised news with frozen daily decisions."""

from datetime import date, datetime, time, timedelta
from itertools import groupby
import json

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .journal import _transaction, _utc
from .events import _has_events, _scope, _validate, _write_events
from .operations import _read, writer
from .facts import _check, _fingerprint


def validate_settings(plan):
    opts, source = plan["events"], plan["routes"]["daily" if plan.get("observation_only") else "events"]
    start, end = (time.fromisoformat(opts[k]) for k in ("start_at", "end_at"))
    official = opts["official_sources"]
    _check(type(opts.get("market_observation", False)) is bool
           and opts.keys() - {"market_observation"} == {"start_at", "end_at", "interval_seconds", "official_sources", "start_date"}
           and start.tzinfo is None and end.tzinfo is None and start < end
           and type(opts["interval_seconds"]) is int and 0 < opts["interval_seconds"] <= 86400
           and date.fromisoformat(opts["start_date"]).isoformat() == opts["start_date"]
           and opts["start_date"] <= parse_timestamp(plan["valid_until"]).astimezone(CHINA).date().isoformat()
           and {source["source"], source["upstream"]} <= set(plan["sources"])
           and official in ([], [source["source"]]), "须明确公告时段、增量起日、来源及官方权限")


def next_events(plan, now, job):
    """Return the next Beijing polling instant, honouring the shared retry deadline."""
    opts = plan["events"]
    today = now.astimezone(CHINA).date()
    start, end = (datetime.combine(today, time.fromisoformat(opts[k]), CHINA) for k in ("start_at", "end_at"))
    earliest = max(start, datetime.combine(date.fromisoformat(opts["start_date"]), start.time(), CHINA))
    due = max(now, earliest, parse_timestamp(job["next"]) if "next" in job else now)
    return due if due < end else max(start + timedelta(days=1), due)


def _has_scope(con, batch, now, anchor):
    # The private request journal survives a business-data restore. Never
    # skip over events absent from the restored archive.
    if anchor:
        _check(_has_events(con) and con.execute(
            "SELECT 1 FROM news_events WHERE mode='daily' AND digest=? AND imported_at<=?",
            (anchor, _utc(now))).fetchone(), "公告游标早于或超出可核对的本机原件")
    return bool(con.execute("""SELECT 1 FROM runs WHERE mode='daily' AND batch_id=? AND as_of<=? LIMIT 1""",
                            (batch, _utc(now))).fetchone())


def _associate(con, batch, events, received):
    """Use the original chain for a correction, even if a newer day now exists."""
    indexed, pending = {}, []
    stamp = _utc(received)
    stored = _has_events(con)
    for event in events:
        key, prior, entity = event["event_id"], event["previous_id"], event["entity_id"]
        if stored:
            for day, ident, raw in con.execute("""
                    SELECT s.trade_date,e.event_id,e.record FROM news_events e
                    JOIN signals s ON s.mode=e.mode AND s.signal_id=e.signal_id
                    JOIN runs r ON r.id=s.run_id
                    WHERE e.mode='daily' AND r.batch_id=? AND s.entity_id=?
                    AND e.event_id IN (?,?) AND e.imported_at<=?""", (batch, entity, key, prior, stamp)):
                seen = indexed.setdefault((entity, ident), (day, json.loads(raw)))
                _check(seen[0] == day, "该证券的事件编号不能唯一定位原判")
        if (entity, key) in indexed:
            _, old = indexed[entity, key]
            # A crash after the business commit may precede cursor persistence.
            # Preserve the first local receipt and reject changed source content.
            _check(all(old[k] == v for k, v in event.items() if k not in {"known_at", "received_time"}),
                   "相同事件编号的原件有变更，需要关联更正")
            continue
        if prior is not None:
            _check((entity, prior) in indexed, "前序公告尚未到件或不属于本批证券")
            day = indexed[entity, prior][0]
        else:
            found = con.execute("""SELECT s.trade_date FROM signals s JOIN runs r ON r.id=s.run_id
                    WHERE s.mode='daily' AND r.batch_id=? AND s.entity_id=? AND r.as_of<=?
                    ORDER BY s.trade_date DESC LIMIT 1""", (batch, entity, stamp)).fetchone()
            _check(found, "公告证券不在核准日线范围内")
            day = found[0]
        indexed[entity, key] = day, event
        pending.append((day, event))
    return pending


def collect_events(reader, db, required_bytes, *, independent=False):
    """Consume one ordered page. Neither holdings nor signal identifiers leave the host."""
    plan = reader.plan
    validate_settings(plan)
    opts, route, batch = plan["events"], plan["routes"]["events"], plan["batch_id"]
    start = reader.checked_time()
    due = next_events(plan, start, reader.state["jobs"].get("events", {}))
    if due > start:
        return dict(state="waiting", next=_utc(due))
    interval = timedelta(seconds=opts["interval_seconds"])
    feed = _fingerprint([batch, opts["start_date"], opts["official_sources"], plan["evidence_ref"],
                         route["url"], route["source"], route["upstream"]])
    cursor = reader.state.get("event_cursor", {})
    after = cursor["offset"] if cursor.get("feed") == feed else 0
    anchor = cursor.get("anchor") if after else None
    _check(type(after) is int and after >= 0 and (not after or anchor), "公告增量位置异常")
    ready = False
    if db.exists():
        with _read(db) as con:
            ready = _has_scope(con, batch, start, anchor)
    if not ready:
        if opts.get("market_observation") and not independent:
            from .market_news import poll
            start = poll(reader, db, start)
        return dict(state="partial", accepted=0, reused=0, next=_utc(start + interval))
    page, received, _ = reader.request("events", "daily", start_date=opts["start_date"], after=after)
    _check(page.keys() == {"source", "upstream", "batch_id", "after", "events"}
           and all(page[k] == route[k] for k in ("source", "upstream")) and page["batch_id"] == batch
           and type(page["after"]) is int and page["after"] == after and isinstance(page["events"], list)
           and start <= received <= reader.checked_time() and next_events(plan, received, {}) == received,
           "公告响应批次、来源、实收时点或增量位置不符")

    rights = dict(mode="daily", batch_id=batch, sources=[route["source"], route["upstream"]],
                  official_sources=opts["official_sources"], evidence_ref=plan["evidence_ref"],
                  local_analysis_and_archive=plan["local_analysis_and_archive"], valid_until=plan["valid_until"])
    events = []
    for item in page["events"]:
        _check(item["source"] == route["source"] and not {"received_time", "known_at"} & item.keys()
               and parse_timestamp(item["published_at"]).astimezone(CHINA).date().isoformat() >= opts["start_date"],
               "来源不得代填实收和本机知悉时间，或超出约定公告起日")
        event = dict(item, received_time=_utc(received), known_at=_utc(received))
        _validate(event, rights, received)
        events.append(event)

    count = 0
    if events:
        with writer(db, required_bytes=required_bytes):
            now = reader.checked_time()
            _check(received <= now and next_events(plan, now, {}) == now, "公告写入不在许可时段")
            with _transaction(db, now) as (con, _):
                _check(_has_scope(con, batch, received, anchor), "公告接收期间原判留档已变化")
                pending = _associate(con, batch, events, received)
                # Preserve the feed order even when successive corrections switch days.
                for day, group in groupby(pending, key=lambda row: row[0]):
                    data = dict(mode="daily", trade_date=day, batch_id=batch, events=[event for _, event in group])
                    permit = dict(rights, trade_date=day)
                    _scope(data, permit, now)
                    count += _write_events(con, db, data, permit, now)
                anchor, = con.execute("""SELECT e.digest FROM news_events e
                    JOIN signals s ON e.mode=s.mode AND e.signal_id=s.signal_id
                    JOIN runs r ON r.id=s.run_id WHERE e.mode='daily' AND r.batch_id=?
                    ORDER BY e.rowid DESC LIMIT 1""", (batch,)).fetchone()
                final = reader.checked_time()
                _check(now <= final and next_events(plan, final, {}) == final, "公告提交不在许可时段")
    reader.state["event_cursor"] = dict(feed=feed, offset=after + len(events), anchor=anchor)
    try:
        reader.save()
    except Exception:
        # A scheduler retry must replay the last durable offset, even in this process.
        if cursor:
            reader.state["event_cursor"] = cursor
        else:
            reader.state.pop("event_cursor")
        raise
    if opts.get("market_observation"):
        from .market_news import poll
        received = poll(reader, db, reader.checked_time())
    # Even an empty response is not evidence of complete announcement coverage.
    return dict(state="events", accepted=count, reused=len(events) - count, next=_utc(received + interval))
