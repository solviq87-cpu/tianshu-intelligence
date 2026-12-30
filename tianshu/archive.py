"""Freeze daily evidence locally. This module has no delivery mechanism."""

from contextlib import closing, contextmanager, suppress
from datetime import date, datetime, time, timedelta, timezone
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from tools.verify_daily import CHINA
from .storage import layout, migrate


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
            if {"news_events", "notice_events"} <= tables:
                from .outbox import expire_changes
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


def save(db: Path, run: dict, now: datetime, *, closing=None) -> None:
    """Atomically freeze a complete batch and create eligible daily reviews."""
    with _transaction(db, now) as (con, instant):
        mode, day, batch, as_of, end = _header(run)
        if mode == "daily" and as_of > instant:
            raise ValueError("日线判定时刻晚于当前时间")
        frozen = json.dumps(run, ensure_ascii=False, allow_nan=False, sort_keys=True)
        key = mode, day, batch
        existing = con.execute(
            "SELECT id,frozen FROM runs WHERE mode=? AND trade_date=? AND batch_id=?", key
        ).fetchone()
        if existing:
            if existing[1] != frozen:
                raise ValueError("该批次已有不同内容，原记录保持不变")
            # An identical payload cannot repair a missing signal or review.
            list(_checked_runs(con, existing[0]))
            from .pool_archive import check_pools
            check_pools(con, existing[0])
            from .review import check_reviews
            check_reviews(con, existing[0])
            return
        if mode == "daily" and "authorization_until" in run and instant >= _utc(run["authorization_until"]):
            raise ValueError("本批日线授权已到期，不新增留档或待审记录")
        if closing:
            from .session_store import capture_closing
            capture_closing(con, db, run, now, **closing)
        run_id = con.execute(
            "INSERT INTO runs(mode,trade_date,batch_id,as_of,frozen) VALUES(?,?,?,?,?)",
            (*key, as_of, frozen),
        ).lastrowid
        for row in run["rows"]:
            entity, signal, review_end = _signal(row, mode, end)
            entry_id = con.execute(
                "INSERT INTO signals(run_id,mode,trade_date,entity_id,signal_id) VALUES(?,?,?,?,?)",
                (run_id, mode, day, entity, signal),
            ).lastrowid
            if review_end is not None:
                con.execute("INSERT INTO reviews(signal,expires_at,expired) VALUES(?,?,?)",
                            (entry_id, review_end, int(review_end <= instant)))
        from .session_store import session_for_run
        from .pool_archive import capture_pools
        session = session_for_run(con, run)
        scored = capture_pools(con, run_id, run, session)
        from .shadow import capture_isolated
        capture_isolated(con, run_id, scored, instant)
        from .review import capture_review
        capture_review(con, run_id, scored, instant, session)
        from .tracking import record_tracking
        record_tracking(con, run, now)
        from .outbox import capture_reviews
        capture_reviews(con, instant, run_id)
        if mode == "daily":
            from .notice_topics import capture_close
            capture_close(con, db, run_id, now)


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


def list_runs(db: Path, now: datetime) -> list[dict]:
    """Return copies in descending observation order, with local review state."""
    if not db.exists():
        return []
    with _transaction(db, now) as (con, _):
        return list(_checked_runs(con))


def verify_runs(con):
    """Inspect complete source snapshots, including archives predating close reviews."""
    from .evidence import project_evidence
    count = 0
    for run in _checked_runs(con):
        project_evidence(run)
        count += 1
    return count


def check_domains(con):
    from .session_store import check_sessions
    check_sessions(con)
    from .refresh import check_refresh
    check_refresh(con)
    from .pool_archive import check_pools
    check_pools(con)
    from .events import check_events
    check_events(con)
    from .tracking import check_tracking
    check_tracking(con)
    from .outbox import check_outbox
    check_outbox(con)
    from .review import check_reviews
    check_reviews(con)
    from .study import check_studies
    check_studies(con)
    from .shadow import check_shadows
    check_shadows(con)
    from .operations import check_operations
    check_operations(con)


def backup(db: Path, destination: Path) -> None:
    """Copy a consistent snapshot without replacement. Restore to a new file
    with backup(snapshot, new_db), verify with list_runs, then switch paths.
    """
    try:
        if (db.is_symlink() or destination.resolve() != Path(os.path.abspath(destination))
                or "credentials" in destination.parts or destination.name.endswith((".owner.sqlite", ".owner-bound"))):
            raise ValueError("只允许备份业务库到独立本机路径")
        siblings = [destination.with_name(destination.name + suffix) for suffix in ("-wal", "-shm", "-journal")]
        siblings += [destination.parent / folder / (destination.name + suffix)
                     for folder, suffix in (("credentials", ".owner.sqlite"), ("runtime", ".owner-bound"))]
        if any(os.path.lexists(p) for p in siblings):
            raise ValueError("目标路径已有本机身份或数据库附属文件")
        with TemporaryDirectory(dir=destination.parent) as folder:
            temp = Path(folder) / "archive.sqlite"
            temp.touch(mode=0o600, exist_ok=False)
            with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as src, \
                    closing(sqlite3.connect(temp)) as dest:
                src.execute("PRAGMA trusted_schema=OFF")
                dest.execute("PRAGMA trusted_schema=OFF")
                src.backup(dest)
                layout(dest)
                if dest.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise ValueError("备份校验失败")
                # Validate the copy itself before making it visible at destination.
                verify_runs(dest)
                check_domains(dest)
            # Publish only the verified snapshot. link fails if the target exists.
            os.link(temp, destination)
    except (sqlite3.Error, OSError) as exc:
        raise ValueError("无法备份，请检查源库及目标路径，已有文件不会覆盖") from exc
