"""Scheduled close. The scheduler supplies the source reader and its first receipts."""
from datetime import datetime, time
from decimal import Decimal
import json
from pathlib import Path
from time import perf_counter_ns

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _source_id, normalized_id
from .archive import _checked_runs, daily_deadline, save
from .evidence import project_evidence
from .operations import _read, batch_guard, record_timings
from .facts import _canonical, _check, _decision_sources, _scheduled_closure, _simulated_source, traded_scope
from .pipeline import _authorize, analyze
from .pool_archive import require_close_pools
from .review import _records


class EvidenceConflict(ValueError):
    """Contradictory complete source records must be inspected, never auto-replaced."""


def _window(permit, now):
    """Reject an unlicensed, closed or wrong-day request before calling either source."""
    _check(now.utcoffset() is not None, "自动收盘时钟缺少时区")
    day = now.astimezone(CHINA).date()
    _check(permit.keys() == {
        "mode", "trade_date", "batch_id", "sources", "evidence_ref", "local_analysis_and_archive",
        "valid_until", "calendar", "master"} and permit["mode"] == "daily"
        and permit["trade_date"] == day.isoformat() and normalized_id(permit["batch_id"])
        and normalized_id(permit["evidence_ref"]) and permit["local_analysis_and_archive"] is True
        and isinstance(permit["sources"], list) and len(set(map(_source_id, permit["sources"]))) >= 2
        and not any(map(_simulated_source, permit["sources"])),
        "自动收盘须提供当日完整授权")
    close = datetime.combine(day, time(15), CHINA)
    end = daily_deadline(permit["trade_date"], parse_timestamp(permit["valid_until"]))
    calendar, master = permit["calendar"], permit["master"]
    required = {"source", "trade_date", "known_at"}
    _check(calendar.keys() == required | {"is_open", "session_close"}
           and master.keys() == required | {"securities"}, "日历或名册字段不符")
    _check(calendar["is_open"] is True and not _scheduled_closure(day)
           and parse_timestamp(calendar["session_close"]) == close and close <= now < end,
           "尚未收盘、已过期或当日休市")
    for item in (calendar, master):
        _check(item["trade_date"] == permit["trade_date"] and item["source"] in permit["sources"]
               and parse_timestamp(item["known_at"]) <= now, "日历或名册尚未核准")
    _decision_sources((calendar["source"], master["source"]))
    traded_scope(master)
    return end


def _result(state, run):
    return dict(state=state, rows=len(run["rows"]),
                eligible=sum(row["status"] == "eligible" for row in run["rows"]))


def _completed(db, permit, now):
    """A crash after commit must not cause a second download, decision or plan."""
    if not db.exists():
        return None
    day, batch = permit["trade_date"], permit["batch_id"]
    with _read(db) as con:
        found = con.execute("SELECT id FROM runs WHERE mode='daily' AND trade_date=? AND batch_id=?",
                            (day, batch)).fetchone()
        if not found:
            frozen = con.execute("SELECT entity_id FROM signals WHERE mode='daily' AND trade_date=?", (day,))
            _check(all(entity not in permit["master"]["securities"] for entity, in frozen),
                   "当日证券已有其他批次原判")
            return None
        run, = _checked_runs(con, found[0])
        cutoff = parse_timestamp(run["as_of"])
        _check(cutoff <= now and run["authorization_ref"] == permit["evidence_ref"]
               and run["authorization_until"] == permit["valid_until"]
               and run["session_evidence"] == _canonical([permit["calendar"], permit["master"]]),
               "本批许可、名册或时刻与原判不符")
        ref, data = json.loads(run["frozen_inputs"], parse_float=Decimal)
        _authorize(data, ref, permit, day, now, cutoff)
        project_evidence(run)
        require_close_pools(con, found[0], run)
        _check(("daily", day, batch) in dict(_records(con, found[0])), "缺少本批收盘复盘")
        return _result("complete", run)


def auto_close(db, permit, fetch, *, clock, required_bytes=None, decision_time=None, closing=None):
    """Collect today's close and independent reference, then use the ordinary atomic write.

    decision_time is the local first time *both* inputs were available. A resumed
    job supplies that same instant from its durable receipts, never a new cutoff.
    """
    try:
        db, start = Path(db), clock()
        end = _window(permit, start)
        completed = _completed(db, permit, start)
        if completed:
            return completed

        begin = perf_counter_ns()
        data = fetch("daily")
        received = clock()
        end = min(end, parse_timestamp(data["expires_at"]))
        _check(start <= received < end and data["mode"] == "daily"
               and data["calendar_source"] == permit["calendar"]["source"]
               and data["master_source"] == permit["master"]["source"]
               and data["market"]["source"] in permit["sources"]
               and all(data["market"][k] == permit[k] for k in ("trade_date", "batch_id"))
               and parse_timestamp(data["market"]["known_at"]) <= received
               and all(parse_timestamp(ev["known_at"]) <= received for ev in data["evidence"])
               and all(obs["source"] in permit["sources"] and parse_timestamp(obs["received_time"]) <= received
                       for obs in data["observations"]),
               "日线错批、未到可知时点或已失效")
        reference = fetch("reference")
        decision = decision_time() if callable(decision_time) else decision_time
        now = clock()
        if decision_time is None:
            decision = now
        source_cutoff = parse_timestamp(reference["as_of"])
        _check(received <= now < end and source_cutoff <= decision <= now,
               "核价或收齐时点不符，暂停自动收盘")
        if parse_timestamp(reference["benchmark"]["known_at"]) > source_cutoff:
            raise EvidenceConflict("核价可知时间晚于原件截止时点，保留原件并暂停本批")
        # Keep source times and the original independent response intact.
        ref = reference | {"as_of": decision.astimezone(CHINA).isoformat()}
        loaded = perf_counter_ns()
        try:
            run = analyze(data, ref, now, permit, db=db)
        except ValueError as exc:
            raise EvidenceConflict("收齐的原件无法通过判定，暂停本批并保留核对材料") from exc
        analyzed = perf_counter_ns()
        with batch_guard(db, "run", run, now, required_bytes=required_bytes) as state:
            stamp = clock()
            _check(now <= stamp < end, "写入前时钟回拨或已过期")
            checked = stamp
            end = min(end, parse_timestamp(run["expires_at"]))

            def check_permission():
                nonlocal checked
                current = clock()
                _check(checked <= current < end, "收盘提交前时钟回拨、数据或授权已过期")
                checked = current

            save(db, run, stamp, closing=closing, check_permission=check_permission)
        finished = perf_counter_ns()
        try:
            record_timings(db, {"load": [(loaded-begin)/1e6], "analyze": [(analyzed-loaded)/1e6],
                                "archive": [(finished-analyzed)/1e6]}, stamp)
        except (OSError, ValueError):
            # A metrics write cannot invalidate the committed close.
            pass
        return _result(state, run)
    except (KeyError, TypeError, AttributeError, ArithmeticError, RecursionError) as exc:
        raise ValueError("自动收盘许可、时刻或回包字段异常") from exc
