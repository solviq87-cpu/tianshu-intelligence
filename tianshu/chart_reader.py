"""Read one already-authorised local chart. No network, cache or signal writes."""

from contracts.observation import parse_timestamp
from .journal import _checked_runs, _transaction, _utc
from .chart_evidence import chart_series
from .events import apply_events
from .market import overview
from .rotation import rotation
from .evidence import _trim, project_evidence
from .review import frozen_sector_context


def _selected(con, now, demo, signal, snapshot):
    # The signal alone is only unique within its mode. Check the complete
    # candidate batch against the signal/review indexes before accepting it.
    modes = ("synthetic", "synthetic") if demo else ("daily", "historical")
    for run_id, in con.execute("""
            SELECT r.id FROM signals s JOIN runs r ON r.id=s.run_id
            WHERE s.signal_id=? AND s.mode IN (?,?) ORDER BY r.as_of DESC,r.id DESC""",
            (signal, *modes)):
        run, = _checked_runs(con, run_id)
        if (run["mode"] == "synthetic") != demo:
            continue
        if run["mode"] == "daily" and parse_timestamp(run["as_of"]) > now:
            continue
        for row in run["rows"]:
            if row["signal_id"] == signal and row["snapshot_id"] == snapshot:
                return run_id, run, row["entity_id"]
    return None


def _stock_history(con, target, entity):
    # Need every earlier observation, even for minute charts: adjustment
    # evidence, gaps, and announcement markers have distinct time windows.
    # Drive from runs, not signals. A missing child index row must fail
    # validation instead of silently shortening the stock's price history.
    args = target["mode"], target["trade_date"], _utc(target["as_of"])
    for run_id, in con.execute("""
            SELECT id FROM runs WHERE mode=? AND trade_date<? AND as_of<=?
            ORDER BY trade_date DESC""", args):
        previous, = _checked_runs(con, run_id)
        previous["rows"] = [r for r in previous["rows"] if r["entity_id"] == entity]
        if not previous["rows"]:
            continue
        # Verify and discard each day's private input before advancing to
        # the next batch. No history-wide array of original receipts.
        project_evidence(previous, subset=True)
        _trim(previous)
        previous.pop("rotation_evidence", None)
        yield previous


def read_chart(db, now, demo, signal, snapshot, *, period="day", basis="unadjusted", sectors=False):
    """Return the existing chart/rotation contract, or None for a missing pair."""
    if not db.exists():
        return None
    with _transaction(db, now) as (con, _):
        if con.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("留档存在未关联的信号或待审记录")
        selected = _selected(con, now, demo, signal, snapshot)
        if selected is None:
            return None
        key, target, entity = selected
        runs = [target]
        if sectors:
            approved, history = frozen_sector_context(con, key, target)
            _trim(target)
            runs.extend(history)
        else:
            runs.extend(_stock_history(con, target, entity))
        apply_events(con, runs, now, demo)

    # Compute the whole same-batch comparison exactly once. No read path
    # returns runs, frozen inputs, source receipts or the underlying indexes.
    project_evidence(target, sectors=sectors)
    if sectors:
        result = rotation(target, runs)
        result["focus"] = [e for e in result["focus"] if e in approved]
        return result
    target["market_view"] = overview(target)
    return chart_series(runs, target, entity, period, basis)
