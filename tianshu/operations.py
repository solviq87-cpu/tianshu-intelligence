"""Archive verification and local operational measurements."""

from datetime import timedelta
from pathlib import Path

from contracts.observation import parse_timestamp
from .archive import check_domains, verify_runs
from .journal import _transaction, _utc
# Existing callers use the same lock, batch and validation functions as writers.
from .batch import (_LOCAL, _exclusive, _exists, _job, _measure, _read, batch_guard, capacity,
                    check_operations, service, writer)
from .session import market_phase


def _samples(data):
    if data is None:
        return
    if not isinstance(data, dict) or not data.keys() <= set(_LOCAL):
        raise ValueError("仅接收已知本机阶段的实测耗时")
    for stage, values in data.items():
        if not isinstance(values, (list, tuple)):
            raise ValueError("每个阶段须提供毫秒样本数组")
        for value in values:
            yield stage, _measure(value)


def record_timings(db, samples, now, *, demo=False):
    """Persist measured local durations outside the guarded business write."""
    if type(demo) is not bool:
        raise ValueError("阶段测量用途须明确")
    points = list(_samples(samples))
    if not points:
        return
    with writer(db), _transaction(Path(db), now) as (con, stamp):
        con.executemany("INSERT INTO operation_timings VALUES(?,?,?,?)",
                        ((int(demo), stamp, stage, value) for stage, value in points))


def verify_archive(db, *, checks=()):
    """Inspect a restored file read-only, including caller-supplied domain checks."""
    with _read(db) as con:
        if con.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("恢复副本结构校验失败")
        runs = verify_runs(con)
        check_domains(con)
        for check in checks:
            check(con)
        captures = con.execute("SELECT count(*) FROM captures").fetchone()[0] if _exists(con, "captures") else 0
        return dict(runs=runs, captures=captures)


def distribution(values):
    """Empirical nearest-rank percentiles. Exactly 1000 ms is not over 1 s."""
    ordered = sorted(_measure(v) for v in values)
    n = len(ordered)
    return dict(count=n, p50_ms=ordered[(n-1)//2] if n else None,
                p95_ms=ordered[(95*n-1)//100] if n else None, max_ms=ordered[-1] if n else None,
                over_1s_ratio=sum(v > 1000 for v in ordered) / n if n else None)


def _progress(con, demo, stages):
    completed, resumed, unfinished, latest = set(), 0, [], None
    if con:
        for kind, table in (("run", "runs"), ("session", "captures")):
            if not _exists(con, table):
                continue
            for mode, day, batch, at in con.execute(
                    f"SELECT mode,trade_date,batch_id,as_of FROM {table} WHERE (mode='synthetic')=?", (demo,)):
                completed.add(_job(kind, mode, day, batch, at))
                stamp = _utc(parse_timestamp(at))
                latest = max(stamp, latest or stamp)
        if _exists(con, "operation_attempts"):
            check_operations(con)
            for key, count, kind, mode, day, stamp, attempt in con.execute(
                    """SELECT identity,attempts,kind,mode,trade_date,as_of,attempted_at FROM operation_attempts
                    WHERE (mode='synthetic')=? ORDER BY attempted_at DESC""", (demo,)):
                if key not in completed:
                    unfinished.append(dict(kind=kind, mode=mode, trade_date=day, as_of=stamp, attempted_at=attempt,
                                           attempts=count))
                resumed += count > 1
        if _exists(con, "operation_timings"):
            for stage, ms in con.execute("SELECT stage,ms FROM operation_timings WHERE demo=?", (demo,)):
                if stage not in _LOCAL:
                    raise ValueError("阶段测量记录异常")
                stages[stage].append(ms)
    return dict(completed=len(completed), unfinished=len(unfinished), pending=unfinished,
                resumed=resumed, last_as_of=latest)


def _coverage(session, demo, market_entities, stages):
    unknown = dict.fromkeys(("roster", "available", "received_10m", "market_total",
                             "market_covered_10m", "focus", "focus_received", "failed"))
    if not session or "unavailable" in session:
        return unknown
    if (session["mode"] == "synthetic") != demo:
        raise ValueError("不能混用样例与私有盘中观测")
    summary = session["coverage"]
    rows = session["rows"]
    ids = {r["entity_id"] for r in rows}
    if len(ids) != len(rows) or len(ids) != summary["total"]:
        raise ValueError("观测名册重复或不完整")
    now = parse_timestamp(session.get("checked_at", session["as_of"]))
    recent = set()
    stages["source_to_receive"].extend(summary["delays_ms"])
    for row in rows:
        stages["focus_interval"].extend(row.get("intervals_ms", ()))
        if row.get("price") is None or row.get("kind") == "indicative":
            continue
        source, receipt = (parse_timestamp(row[k]) for k in ("source_time", "received_time"))
        if not source <= receipt <= now:
            raise ValueError("源时刻、实收或观测时刻倒序")
        lag = now - source
        stages["source_age"].append(lag / timedelta(milliseconds=1))
        if (lag <= timedelta(minutes=10) and now < parse_timestamp(row["valid_until"])
                and market_phase(source) == market_phase(now)):
            recent.add(row["entity_id"])
    total = covered = None
    if market_entities is not None:
        if not isinstance(market_entities, (set, frozenset)) or not market_entities:
            raise ValueError("全市场覆盖须提供已独立核对的完整证券集合")
        total = len(market_entities)
        if session["mode"] == "intraday" and market_phase(now) in ("上午连续竞价", "下午连续竞价"):
            covered = recent == ids == market_entities
    market = summary.get("market")
    if market:
        if market_entities is not None:
            raise ValueError("同批不能重复指定独立名册")
        total, covered = market["total"], market["covered_10m"]
    return dict(roster=len(rows), market=market, timely=summary.get("timely"), available=summary["available"], received_10m=len(recent),
                market_total=total, market_covered_10m=covered, focus=summary["focus"],
                focus_received=sum(r["focus"] and r["entity_id"] in recent for r in rows),
                failed=summary["failed"])


def operations_status(db, *, demo=False, session=None, required_bytes=None, samples=None,
                      market_entities=None, clock_offsets_ms=()):
    """Public aggregates only. The caller verifies the dated market roster.

    Clock offsets are independent clock measurements, never quote transport
    delays. The latest ten-minute window cannot prove sustained refresh cadence.
    """
    if type(demo) is not bool:
        raise ValueError("阶段测量用途须明确")
    stages = {k: [] for k in (*_LOCAL, "source_to_receive", "source_age", "focus_interval", "clock_offset")}
    if session and session.get("time_proof", {}).get("offsets_ms"):
        if clock_offsets_ms:
            raise ValueError("同批不能重复指定独立校时记录")
        clock_offsets_ms = session["time_proof"]["offsets_ms"]
    stages["clock_offset"].extend(abs(_measure(v, signed=True)) for v in clock_offsets_ms)
    for key, value in _samples(samples):
        stages[key].append(value)
    if Path(db).exists():
        with _read(db) as con:
            progress = _progress(con, demo, stages)
    else:
        progress = _progress(None, demo, stages)
    coverage = _coverage(session, demo, market_entities, stages)
    return dict(capacity=capacity(db, required_bytes), batches=progress, coverage=coverage,
                stages={key: distribution(v) for key, v in stages.items()})
