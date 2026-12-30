"""Shared transactional archive primitives. No dependency on producers of domain records."""

from contextlib import closing, contextmanager, suppress
from datetime import date, datetime, time, timedelta
import json
from pathlib import Path
import sqlite3

from tools.verify_daily import CHINA
from .facts import _utc
from .notice_log import expire_changes
from .storage import layout, migrate


def _label(obj: dict, key: str) -> str:
    s = obj[key]
    if not isinstance(s, str) or not s or s.strip() != s or not s.isprintable():
        raise ValueError("留档标识无效")
    return s


def daily_deadline(day: str, expires: datetime) -> datetime:
    """Use the same Beijing boundary for the archive and its read-only view."""
    midnight = datetime.combine(date.fromisoformat(day) + timedelta(days=1), time.min, CHINA)
    return min(expires, midnight)


def _header(run):
    mode, day, batch = (_label(run, k) for k in ("mode", "trade_date", "batch_id"))
    if (mode not in ("daily", "historical", "synthetic")
            or date.fromisoformat(day).isoformat() != day):
        raise ValueError("留档模式或日期无效")
    as_of, end = _utc(run["as_of"]), _utc(run["expires_at"])
    if mode == "daily":
        if "authorization_until" in run and end > _utc(run["authorization_until"]):
            raise ValueError("当日日线有效期超过许可期限")
        end = _utc(daily_deadline(day, datetime.fromisoformat(end)))
    if as_of >= end or not isinstance(run["rows"], list) or not run["rows"]:
        raise ValueError("留档时段或记录无效")
    return mode, day, batch, as_of, end


def _signal(row, mode, end):
    if row["status"] not in ("eligible", "blocked", "observe", "no_match"):
        raise ValueError("留档状态无效")
    review_end = end if mode == "daily" and row["status"] == "eligible" else None
    return _label(row, "entity_id"), _label(row, "signal_id"), review_end


@contextmanager
def _transaction(db: Path, now: datetime, *, notice_deadlines=None):
    try:
        instant = _utc(now)
        with suppress(FileExistsError):
            db.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("PRAGMA trusted_schema=OFF")
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("BEGIN IMMEDIATE")
            version, schema = layout(con, empty=True)
            con.execute("""CREATE TABLE IF NOT EXISTS runs(
                id INTEGER PRIMARY KEY, mode TEXT, trade_date TEXT, batch_id TEXT,
                as_of TEXT NOT NULL, frozen TEXT NOT NULL,
                UNIQUE(mode, trade_date, batch_id))""")
            # One daily window per security. Test and historic replays have
            # separate namespaces and can never own a real pending review.
            con.execute("""CREATE TABLE IF NOT EXISTS signals(
                id INTEGER PRIMARY KEY, run_id INTEGER NOT NULL REFERENCES runs(id),
                mode TEXT, trade_date TEXT, entity_id TEXT, signal_id TEXT,
                UNIQUE(mode, trade_date, entity_id), UNIQUE(mode, signal_id))""")
            con.execute("""CREATE TABLE IF NOT EXISTS reviews(
                signal INTEGER PRIMARY KEY REFERENCES signals(id),
                expires_at TEXT NOT NULL, expired INTEGER NOT NULL)""")
            migrate(con, version)
            # Persist expiry even on read, so a clock rollback cannot revive it.
            before = con.total_changes
            con.execute("UPDATE reviews SET expired=1 WHERE expired=0 AND expires_at<=?",
                        (instant,))
            tables = {name for kind, name, _ in schema if kind == "table"}
            if "notice_topics" in tables:
                con.execute("UPDATE notice_topics SET expired=1 WHERE expired=0 AND expires_at<=?", (instant,))
            if "session_signals" in tables:
                con.execute("UPDATE session_signals SET expired=1 WHERE expired=0 AND cap<=?", (instant,))
            if {"news_events", "notice_events"} <= tables:
                expire_changes(con, instant, notice_deadlines)
            # A rejected preview or dispatch must not undo an observed expiry.
            # Keep the writer lock, rolling back all work by the caller on error.
            expired = con.total_changes != before
            if expired:
                con.execute("SAVEPOINT after_expiry")
            try:
                yield con, instant
            except Exception:
                if expired and con.in_transaction:
                    con.execute("ROLLBACK TO after_expiry")
                    con.commit()
                raise
    except sqlite3.IntegrityError as exc:
        raise ValueError("信号重复或与同日已冻结证券冲突，整批未写入") from exc
    except (sqlite3.Error, OSError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("留档数据或数据库异常") from exc


def _checked_runs(con, only_run_id=None):
    """Cross-check frozen decisions against both indexes, without re-scoring."""
    if only_run_id is None and con.execute("PRAGMA foreign_key_check").fetchone():
        raise ValueError("留档存在未关联的信号或待审记录")
    args = () if only_run_id is None else (only_run_id,)
    signal_filter = " WHERE s.run_id=?" if args else ""
    run_filter = " WHERE id=?" if args else ""
    signals = {
        (run_id, signal): (mode, day, entity, deadline, expired)
        for run_id, signal, mode, day, entity, deadline, expired in con.execute(
            """SELECT s.run_id, s.signal_id, s.mode, s.trade_date, s.entity_id, r.expires_at, r.expired
               FROM signals s LEFT JOIN reviews r ON r.signal=s.id""" + signal_filter, args)
    }
    try:
        for run_id, mode, day, batch, as_of, frozen in con.execute(
                "SELECT id,mode,trade_date,batch_id,as_of,frozen FROM runs" + run_filter
                + " ORDER BY as_of DESC, id DESC", args):
            run = json.loads(frozen)
            *header, end = _header(run)
            if header != [mode, day, batch, as_of]:
                raise ValueError("留档批次与冻结记录不一致")
            for row in run["rows"]:
                entity, signal, deadline = _signal(row, mode, end)
                saved = signals.pop((run_id, signal))
                if saved[:4] != (mode, day, entity, deadline):
                    raise ValueError("信号、证券或待审截止时间与冻结记录不一致")
                expired = saved[4]
                if deadline is None:
                    row["notification"] = "不发送"
                elif expired in (0, 1):
                    row["notification"] = "已过期" if expired else "待审核"
                else:
                    raise ValueError("待审状态无效")
            yield run
    except (KeyError, TypeError, OverflowError, RecursionError, json.JSONDecodeError) as exc:
        raise ValueError("留档记录损坏或信号缺失") from exc
    if signals:
        raise ValueError("留档信号未在冻结记录中找到")
