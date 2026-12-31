"""Freeze daily evidence locally. This module has no delivery mechanism."""

from contextlib import closing
from datetime import datetime
import json
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory

from .journal import _checked_runs, _header, _label, _signal, _transaction, _utc, daily_deadline
from .storage import layout


def save(db: Path, run: dict, now: datetime, *, closing=None, check_permission=None) -> None:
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
        if check_permission:
            check_permission()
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
        from .session_selection import reconcile_signals
        reconcile_signals(con, run, session, now)
        scored = capture_pools(con, run_id, run, session, instant)
        from .shadow import capture_isolated
        capture_isolated(con, run_id, scored, instant)
        from .review import capture_review
        capture_review(con, run_id, scored, instant, session)
        from .tracking import record_tracking
        record_tracking(con, run, now)
        from .notice_queue import capture_reviews
        capture_reviews(con, instant, run_id)
        if mode == "daily":
            from .notice_topics import capture_close
            capture_close(con, db, run_id, now)
        if check_permission:
            # Pool calculations and review capture can outlast the import grant.
            check_permission()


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
    from .notice_queue import check_outbox
    check_outbox(con)
    from .review import check_reviews
    check_reviews(con)
    from .study import check_studies
    check_studies(con)
    from .shadow import check_shadows
    check_shadows(con)
    from .batch import check_operations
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
