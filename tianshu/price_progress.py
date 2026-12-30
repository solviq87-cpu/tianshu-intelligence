"""Read a later quote alongside a frozen daily decision, without changing either.

No part of the historical rule evaluation or chart data reads this projection.
"""

from decimal import Decimal
from fractions import Fraction

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .facts import _check, _previous
from .journal import _checked_runs, _transaction, _utc
from .chart_reader import _selected
from .evidence import _source, project_evidence
from .market import _percent, basis_changed
from .session_store import session_at


def _point(entity, run, now):
    if not run.get("frozen_inputs") or parse_timestamp(run.get("verified_at", run["as_of"])) > now:
        return None
    items = [r for r in run["rows"] if r["entity_id"] == entity]
    _check(len(items) == 1, "证券与原始收盘记录不符")
    run["rows"] = items
    project_evidence(run, subset=True)
    return items[0]


def _step(original, previous, day, item, gap):
    if original["name"] != item["name"]:
        return "证券名称变化，身份延续待核"
    if gap:
        return gap
    if previous["trade_date"] != _previous(day):
        return "相邻交易日记录不全"
    if Decimal(previous["price"]) != Decimal(item["prior"]):
        return "适用参考前收与上一收盘不连续"
    if basis_changed(item.get("adjustment"), previous.get("adjustment")):
        return "期间有权益变动或复权因子不连续，原价不可直接比较"
    return None


def _quote(day, item, source, picked, gap):
    price = Fraction(item["price"])
    return dict(trade_date=day, price=item["price"], source=_source(source),
                source_time=item["source_time"], received_time=item["received_time"],
                day_pct=_percent(price / Fraction(item["prior"]) - 1),
                change_pct=None if gap or not picked else _percent(price / Fraction(picked) - 1),
                unavailable=gap)


def _observe(result, tape, now, original, previous, gap):
    if not tape or tape.get("unavailable") or tape.get("mode") != "intraday":
        result["session_note"] = (tape or {}).get("unavailable") or "无当前盘中实收"
        return
    day = tape["trade_date"]
    if day != now.astimezone(CHINA).date().isoformat() or day < previous["trade_date"]:
        result["session_note"] = "盘中日期不适用"
        return
    item = next((r for r in tape["rows"] if r["entity_id"] == original["entity_id"]), None)
    if not item or item["name"] != original["name"]:
        result["session_note"] = "缺同股同名的盘中实收"
        return
    if previous["trade_date"] == day:
        if (item["status"] == "冲突" or item.get("kind") == "close" and item["price"] is not None
                and Decimal(previous["price"]) != Decimal(item["price"])):
            result["session_note"] = "当日收盘观测冲突，请核对原件"
            if result["close"]:
                result["close"].update(change_pct=None, unavailable=result["session_note"])
        else:
            result["session_note"] = "已有当日收盘判定，盘中价格不覆盖收盘"
        return
    if item["status"] != "观察" or item["price"] is None:
        result["session_note"] = "盘中" + item["status"] + "，无现用价格"
        return
    if item.get("kind") not in ("trade", "matched"):
        result["session_note"] = "需实际成交或撮合报价，收盘须独立核价"
        return
    gap = _step(original, previous, day, item, gap)
    quote = _quote(day, item, item["source"], result["picked"], gap)
    result["observation"] = dict(quote, kind=item["kind"], timely=item["timely"], phase=tape["phase"],
                                 reasons=item["reasons"], checked_at=tape["checked_at"])


def read_progress(db, now, demo, signal, snapshot):
    """Show only the same security and purpose, using a single local transaction."""
    if not db.exists():
        return None
    with _transaction(db, now) as (con, instant):
        target = _selected(con, now, demo, signal, snapshot)
        if not target:
            return None
        _, run, entity = target
        original = _point(entity, run, now)
        if not original:
            return None
        mode, day = run["mode"], run["trade_date"]
        picked = original["price"] if original["status"] == "eligible" else None
        result = dict(mode=mode, trade_date=day, signal_id=signal, snapshot_id=snapshot, entity_id=entity,
                      picked=picked, close=None, observation=None, session_note=None)
        previous = dict(trade_date=day, price=original["price"], adjustment=original.get("adjustment"))
        gap = None
        for key, in con.execute("""SELECT r.id FROM runs r JOIN signals s ON r.id=s.run_id
                WHERE r.mode=? AND s.entity_id=? AND r.trade_date>? AND r.as_of<=?
                ORDER BY r.trade_date""", (mode, entity, day, instant)):
            later, = _checked_runs(con, key)
            row = _point(entity, later, now)
            if row is None:
                continue
            after = later["trade_date"]
            gap = _step(original, previous, after, row, gap)
            if row["name"] != original["name"]:
                result["close"] = None
                result["session_note"] = gap
                return result
            result["close"] = _quote(after, row, later["source"], picked, gap)
            previous = dict(result["close"], adjustment=row.get("adjustment"))
        if mode == "daily" and not demo:
            _observe(result, session_at(con, now, False), now, original, previous, gap)
        return result
