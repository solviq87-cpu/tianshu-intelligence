"""Retrospective coverage of original warnings, not a new trigger generator.

V6_BO @ 9afcee50a5de318aa48b6bfa10e152120ec534f1
server.js 13190–13218, 16137–16185, 28358–61.
"""

from collections import defaultdict

from contracts.observation import parse_timestamp
from .daily_patterns import _positive
from .pipeline import _check
from .pool_receipt import market_receipt, missing, projection, sequence


PRESEAL_FIELDS = ("events",)
_NAME = "封板前哨"
_KINDS = {"auction": "竞价预判", "surge": "起涨", "rush": "冲板", "seal": "封板"}


def _timeline(run, packet, rows, events):
    day = run["trade_date"]
    start = parse_timestamp(day + "T09:15:00+08:00")
    opening = parse_timestamp(day + "T09:30:00+08:00")
    cutoff = min(parse_timestamp(packet["source_time"]), parse_timestamp(day + "T23:59:59.999999+08:00"))
    by_stock, seen = defaultdict(list), set()
    for event in events:
        _check(isinstance(event, dict) and event.keys() == {"entity_id", "kind", "at", "known_at"},
               "缺少原始预警身份或时点")
        key, kind = event["entity_id"], event["kind"]
        _check(isinstance(key, str) and key in rows and isinstance(kind, str) and kind in _KINDS,
               "预警类型或同批名册不符")
        at, known = (parse_timestamp(event[k]) for k in ("at", "known_at"))
        _check(start <= at <= known <= cutoff and (key, kind, at) not in seen,
               "预警重复或时点不符")
        seen.add((key, kind, at))
        if kind == "auction":
            _check(known <= opening, "开盘后才获知的记录不能用作竞价预判")
        if kind == "seal":
            bar = rows[key].get("bar") or {}
            upper = _positive(bar.get("upper_limit"))
            if upper and bar.get("high") is not None:
                _check(_positive(bar["high"]) == upper, "封板记录与日内最高价冲突")
        by_stock[key].append((at, known, kind, event["at"]))
    return by_stock


def preseal_projection(run, packet, *, member):
    """Only already recorded predictions count. Display includes unsealed events."""
    if packet is None:
        return {}, {}
    receipt = market_receipt(run, packet, PRESEAL_FIELDS)
    if receipt is None or (events := sequence(receipt[0]["events"])) is None:
        return missing(_NAME, run, "缺同日完整涨停池或原竞价与预警事件归档")
    _, rows, sealed = receipt
    timeline = _timeline(run, packet, rows, events)
    hits, results = 0, []
    for key, history in timeline.items():
        today = key in sealed
        visible = [e for e in history if e[2] != "auction" or today]
        if not visible:
            continue
        first = min((at for at, _, kind, _ in visible if kind == "seal"), default=None)
        before = any(kind == "auction" or kind in ("rush", "surge") and first and known < first
                     for _, known, kind, _ in visible)
        counted = today and before
        hits += counted
        reason = "收盘封板，计入提前预警" if counted else (
            "收盘封板，未证实提前预警" if today else "未收盘封板，不计入提前预警")
        events_at = [f"{stamp} {_KINDS[kind]}" for _, _, kind, stamp in sorted(visible)]
        results.append((rows[key], [reason, *events_at]))
    ratio = f"提前预警 {hits}/{len(sealed)}" if sealed else "收盘封板为零，无可计算比例"
    return projection(_NAME, results, member, f"{ratio}。列表包含未封板及仅记录封板的证券",
                      warned_count=hits, sealed_count=len(sealed))
