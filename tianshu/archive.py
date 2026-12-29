"""Freeze daily evidence locally. This module has no delivery mechanism."""

from contextlib import closing, contextmanager, suppress
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from tools.verify_daily import CHINA


def _utc(value: datetime | str) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("留档时刻必须含时区")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _label(obj: dict, key: str) -> str:
    s = obj[key]
    if not isinstance(s, str) or not s or s.strip() != s or not s.isprintable():
        raise ValueError("留档标识无效")
    return s


def daily_deadline(day: str, expires: datetime) -> datetime:
    """Use the same Beijing boundary for the archive and its read-only view."""
    midnight = datetime.combine(date.fromisoformat(day) + timedelta(days=1), time.min, CHINA)
    return min(expires, midnight)


@contextmanager
def _transaction(db: Path, now: datetime):
    try:
        instant = _utc(now)
        with suppress(FileExistsError):
            db.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(db)) as con, con:
            con.execute("PRAGMA foreign_keys = ON")
            con.execute("BEGIN IMMEDIATE")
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
            # Persist expiry even on read, so a clock rollback cannot revive it.
            con.execute("UPDATE reviews SET expired=1 WHERE expired=0 AND expires_at<=?",
                        (instant,))
            yield con, instant
    except sqlite3.IntegrityError as exc:
        raise ValueError("信号重复或与同日已冻结证券冲突，整批未写入") from exc
    except (sqlite3.Error, OSError, KeyError, TypeError, OverflowError) as exc:
        raise ValueError("留档数据或数据库异常") from exc


def save(db: Path, run: dict, now: datetime) -> None:
    """Atomically freeze a complete batch and create eligible daily reviews."""
    with _transaction(db, now) as (con, instant):
        mode, day, batch = (_label(run, k) for k in ("mode", "trade_date", "batch_id"))
        if (mode not in ("daily", "historical", "synthetic")
                or date.fromisoformat(day).isoformat() != day):
            raise ValueError("留档模式或日期无效")
        as_of, end = _utc(run["as_of"]), _utc(run["expires_at"])
        if mode == "daily":
            end = _utc(daily_deadline(day, datetime.fromisoformat(end)))
        if mode == "daily" and as_of > instant:
            raise ValueError("日线判定时刻晚于当前时间")
        if not isinstance(run["rows"], list):
            raise ValueError("留档记录格式无效")
        frozen = json.dumps(run, ensure_ascii=False, allow_nan=False, sort_keys=True)
        key = mode, day, batch
        existing = con.execute(
            "SELECT frozen FROM runs WHERE mode=? AND trade_date=? AND batch_id=?", key
        ).fetchone()
        if existing:
            if existing[0] != frozen:
                raise ValueError("该批次已有不同内容，原记录保持不变")
            return
        run_id = con.execute(
            "INSERT INTO runs(mode,trade_date,batch_id,as_of,frozen) VALUES(?,?,?,?,?)",
            (*key, as_of, frozen),
        ).lastrowid
        for row in run["rows"]:
            entity = _label(row, "entity_id")
            signal = _label(row, "signal_id")
            if row["status"] not in ("eligible", "blocked", "observe", "no_match"):
                raise ValueError("留档状态无效")
            entry_id = con.execute(
                "INSERT INTO signals(run_id,mode,trade_date,entity_id,signal_id) VALUES(?,?,?,?,?)",
                (run_id, mode, day, entity, signal),
            ).lastrowid
            if mode == "daily" and row["status"] == "eligible":
                con.execute("INSERT INTO reviews(signal,expires_at,expired) VALUES(?,?,?)",
                            (entry_id, end, int(end <= instant)))


def list_runs(db: Path, now: datetime) -> list[dict]:
    """Return copies in descending observation order, with local review state."""
    if not db.exists():
        return []
    with _transaction(db, now) as (con, _):
        reviews = dict(con.execute(
            "SELECT s.signal_id, r.expired FROM reviews r JOIN signals s ON r.signal=s.id"
        ))
        result = []
        for frozen, in con.execute("SELECT frozen FROM runs ORDER BY as_of DESC, id DESC"):
            run = json.loads(frozen)
            for row in run["rows"]:
                state = "不发送"
                if run["mode"] == "daily" and row["status"] == "eligible":
                    state = "已过期" if reviews[row["signal_id"]] else "待审核"
                row["notification"] = state
            result.append(run)
        return result


def backup(db: Path, destination: Path) -> None:
    """Copy a consistent snapshot without replacement. Restore to a new file
    with backup(snapshot, new_db), verify with list_runs, then switch paths.
    """
    try:
        with TemporaryDirectory(dir=destination.parent) as folder:
            temp = Path(folder) / "archive.sqlite"
            temp.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as src, \
                    closing(sqlite3.connect(temp)) as dest:
                src.backup(dest)
                for table in ("runs", "signals", "reviews"):
                    dest.execute(f"SELECT 1 FROM {table} LIMIT 0")
                if (dest.execute("PRAGMA integrity_check").fetchall() != [("ok",)]
                        or dest.execute("PRAGMA foreign_key_check").fetchone()):
                    raise ValueError("备份校验失败")
            # Publish only the verified snapshot. link fails if the target exists.
            os.link(temp, destination)
    except (sqlite3.Error, OSError) as exc:
        raise ValueError("无法备份，请检查源库及目标路径，已有文件不会覆盖") from exc
