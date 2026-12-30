"""Local write coordination and measurements over the existing SQLite archive."""

from contextlib import closing, contextmanager
from datetime import date, timedelta
import json
from math import isfinite
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat

from contracts.observation import parse_timestamp
from .archive import _checked_runs, _header, _label, _transaction, _utc
from .pipeline import _fingerprint
from .session import market_phase
from .storage import layout
from .session_store import _decode


_LOCAL = ("load", "analyze", "archive", "session", "read", "first_paint", "render")
_MODES = {"run": ("synthetic", "historical", "daily"), "session": ("synthetic", "historical", "intraday")}


def capacity(db, required_bytes=None):
    """Report filesystem headroom. Only the caller can supply a minimum."""
    if required_bytes is not None and (type(required_bytes) is not int or required_bytes < 0):
        raise ValueError("所需可用空间须以非负整数字节指定")
    db = Path(db).resolve()
    if db.is_dir():
        raise ValueError("留档路径不能是目录")
    volume = next(p for p in db.parents if p.exists())
    free = shutil.disk_usage(volume).free
    return dict(database_bytes=db.stat().st_size if db.exists() else 0, free_bytes=free,
                required_bytes=required_bytes, enough=None if required_bytes is None else free >= required_bytes)


@contextmanager
def _exclusive(db, role, required_bytes=None):
    """Nonblocking, process-owned advisory lock. Never unlink a live lock inode."""
    db = Path(os.path.abspath(db))
    if db.resolve() != db or db.is_symlink() or "credentials" in db.parts or db.name.endswith(".owner.sqlite"):
        raise ValueError("业务库路径不可指向身份库或符号链接")
    if db.exists() and (not db.is_file() or db.stat().st_nlink != 1):
        raise ValueError("只支持独立的业务库文件")
    db.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lock = db.with_name("." + db.name + "." + role + ".lock")
    flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(lock, flags, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("单实例锁不是独立的普通文件")
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            label = "工作台服务" if role == "service" else "写入任务"
            raise ValueError("本库已有" + label + "或本机无法取得单实例锁") from exc
        if required_bytes is not None and not capacity(db, required_bytes)["enough"]:
            raise ValueError("可用空间低于指定需求，未写入本批")
        yield fd
    finally:
        os.close(fd)


def writer(db, *, required_bytes=None):
    return _exclusive(db, "writer", required_bytes)


def service(db):
    return _exclusive(db, "service")


def _exists(con, table):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()


@contextmanager
def _read(db):
    try:
        with closing(sqlite3.connect(Path(db).resolve().as_uri() + "?mode=ro", uri=True)) as con:
            con.execute("PRAGMA trusted_schema=OFF")
            con.execute("BEGIN")
            layout(con)
            yield con
    except (sqlite3.Error, OSError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("无法核对本机留档或运行记录") from exc


def _job(kind, mode, day, batch, cutoff):
    # A daily batch owns one identity. A session can have multiple cumulative
    # captures with that batch ID, each with its own point-in-time cutoff.
    return _fingerprint([kind, mode, day, batch, cutoff if kind == "session" else None])


def _committed(con, kind, payload, permit):
    scope = tuple(payload[k] for k in ("mode", "trade_date", "batch_id"))
    if kind == "run":
        match = con.execute("SELECT id,frozen FROM runs WHERE mode=? AND trade_date=? AND batch_id=?",
                            scope).fetchone()
        if match:
            if match[1] != json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False):
                raise ValueError("同批已有不同日线原件")
            list(_checked_runs(con, match[0]))
            return True
    elif _exists(con, "captures"):
        match = con.execute("SELECT * FROM captures WHERE mode=? AND trade_date=? AND batch_id=? AND as_of=?",
                            (*scope, _utc(payload["as_of"]))).fetchone()
        if match:
            _decode(match)
            if match[4] != _fingerprint([payload, permit]):
                raise ValueError("同批同一时刻已有不同盘中原件")
            return True
    return False


@contextmanager
def batch_guard(db, kind, payload, now, *, permit=None, required_bytes=None):
    """Wrap save or ingest_session. No job state can replace source validation.

    Commit the attempt before entering the caller. Only the native transaction
    that freezes a run or capture constitutes completion, even on abrupt exit.
    A retry never auto-publishes or replays anything.
    """
    db = Path(db)
    if not isinstance(payload, dict) or not isinstance(kind, str) or kind not in _MODES:
        raise ValueError("不支持的本机批次")
    try:
        if kind == "run":
            mode, day, batch, cutoff, _ = _header(payload)
        else:
            if not isinstance(permit, dict):
                raise ValueError("盘中批次缺少许可记录")
            mode, day, batch = (_label(payload, k) for k in ("mode", "trade_date", "batch_id"))
            cutoff = _utc(parse_timestamp(payload["as_of"]))
        if mode not in _MODES[kind] or date.fromisoformat(day).isoformat() != day:
            raise ValueError("批次用途或日期不符")
    except (KeyError, ValueError, TypeError, OverflowError) as exc:
        raise ValueError("批次身份、用途、时段或许可记录异常") from exc
    key = _job(kind, mode, day, batch, cutoff)
    with writer(db, required_bytes=required_bytes):
        with _transaction(db, now) as (con, stamp):
            prior = con.execute("SELECT attempted_at,attempts,as_of FROM operation_attempts WHERE identity=?",
                                (key,)).fetchone()
            if _committed(con, kind, payload, permit):
                state = "complete"
            else:
                if prior and prior[2] != cutoff:
                    raise ValueError("同一中断批次的原判时刻已变更")
                if prior and prior[0] > stamp:
                    raise ValueError("本机时钟早于上一尝试，暂停续批")
                state = "resume" if prior else "new"
                con.execute("""INSERT INTO operation_attempts VALUES(?,?,?,?,?,?,1)
                    ON CONFLICT(identity) DO UPDATE SET attempted_at=excluded.attempted_at,
                    attempts=attempts+1""", (key, kind, mode, day, cutoff, stamp))
        yield state
        with _read(db) as con:
            if not _committed(con, kind, payload, permit):
                raise ValueError("本批尚无原子留档，保留为未完成")


def _measure(x, *, signed=False):
    if (type(x) not in (int, float) or type(x) is int and x.bit_length() > 63
            or not isfinite(x) or not signed and x < 0):
        raise ValueError("测量须为有效毫秒数")
    return x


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


def check_operations(con):
    """Backup hook, called on the destination before atomic publication."""
    if _exists(con, "operation_attempts"):
        for key, kind, mode, day, cutoff, at, count in con.execute("SELECT * FROM operation_attempts"):
            if (not isinstance(key, str) or not re.fullmatch("[a-f0-9]{64}", key)
                    or mode not in _MODES.get(kind, ()) or _utc(parse_timestamp(at)) != at
                    or date.fromisoformat(day).isoformat() != day or _utc(parse_timestamp(cutoff)) != cutoff
                    or type(count) is not int or count <= 0):
                raise ValueError("批次尝试记录异常")
    if _exists(con, "operation_timings"):
        for demo, at, stage, ms in con.execute("SELECT * FROM operation_timings"):
            if demo not in (0, 1) or _utc(parse_timestamp(at)) != at or stage not in _LOCAL:
                raise ValueError("阶段测量记录异常")
            _measure(ms)


def verify_archive(db, *, checks=()):
    """Inspect a restored file read-only, including caller-supplied domain checks."""
    with _read(db) as con:
        if con.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
            raise ValueError("恢复副本结构校验失败")
        from .archive import check_domains, verify_runs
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
