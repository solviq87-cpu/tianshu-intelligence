"""Shared archive locks, resumable batch writes and local operation record checks."""

from contextlib import closing, contextmanager
from datetime import date
import json
from math import isfinite
import os
from pathlib import Path
import re
import shutil
import sqlite3
import stat

from contracts.observation import parse_timestamp
from .journal import _checked_runs, _header, _label, _transaction, _utc
from .facts import _fingerprint
from .session_receipt import _decode
from .storage import layout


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
