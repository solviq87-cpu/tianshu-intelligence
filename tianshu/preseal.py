"""Reconstruct cold-session warnings, or audit an existing event history.

V6_BO @ 9afcee50a5de318aa48b6bfa10e152120ec534f1
server.js 13190–13218, 16137–16185, 16386–16629, 28358–61, analysis.js 1475–1506.
"""

from collections import defaultdict, deque
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .auction import (AUCTION_FIELDS, _BOARD, _JUNK, _Missing, _need, _ordered, _prior_roles, _strong)
from .daily_patterns import _number, _positive
from .facts import _check, _previous
from .session import market_phase
from .wash import _rounded
from .pool_receipt import identities, market_receipt, missing, projection, sequence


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


def _momentum(history, quote):
    """Use only the prior cache. No part of today's final candle enters a trigger."""
    if len(history) < 25:
        raise _Missing("缺冲板判断所需的25根盘前日线")
    closes = [float(_positive(b["close"])) for b in history]
    highs = [float(_positive(b["high"])) for b in history]
    price = float(quote["price_cny"])
    ceiling = max(highs[-21:-1])
    low = min(closes[-20:])
    amplitude = (max(highs[-20:]) - low) / low * 100
    change = (closes[-1] - closes[-6]) / closes[-6] * 100
    return (25 <= amplitude <= 50 and 0 < change < 15 and price > sum(closes[-20:])/20*.99
            and 5 < (ceiling-price)/ceiling*100 < 18 and closes[-1] >= closes[-2] >= closes[-3]
            and quote["pct"] > 1.5)


def _opening(run, rows, sealed, auction, histories, session):
    if not session or not auction:
        raise _Missing("缺同批竞价原始撮合")
    data, _, closing = _need(market_receipt(run, auction, AUCTION_FIELDS), "缺同批竞价名册")
    _check(closing == sealed, "竞价与封板前哨收盘涨停名单冲突")
    live = {r["entity_id"]: r for r in session["rows"]}
    boards = {key for key in rows if _BOARD.fullmatch(key)}
    if not boards or not boards <= live.keys():
        raise _Missing("缺原主板、创业板开盘撮合")
    capture = parse_timestamp(data["captured_at"])
    _check(capture <= parse_timestamp(session["as_of"]), "竞价时点晚于当批采集")
    opening = _ordered(data["opening"], boards)
    prior = {}
    for key in rows:
        history = histories.get(key, ())
        if len(history) < 2 or history[-1]["trade_date"] != run["trade_date"]:
            raise _Missing("缺竞价相邻交易日")
        prior[key] = history[-2]
    roles = _prior_roles(data, rows, prior, capture, run.get("rotation_evidence") or {})
    strong = _strong(run["trade_date"], opening, live, capture, roles, closing=rows)
    if not strong:
        return []
    secondary = []
    for item in opening:
        key = item["entity_id"]
        if key in strong or _JUNK.search(rows[key]["name"]):
            continue
        gain = _rounded((float(live[key]["auction"]["matched"]["price"]) - float(rows[key]["prior"]))
                        / float(rows[key]["prior"])*100, 2)
        if 1 <= gain <= 5 and item["amount_cny"] > 3000000:
            if _need(item["float_cap_cny"], "缺竞价次强流通市值") >= 4000000000:
                secondary.append(key)
    return [dict(entity_id=key, kind="auction", at=data["captured_at"], known_at=data["captured_at"])
            for key in [*secondary[:120], *strong]]


def _check_scan(shot, rows, live, last):
    from .momentum import _quote
    items = _need(sequence(shot["quotes"]), "缺完整盘中快照")
    _check(all(isinstance(q, dict) for q in items), "盘中快照缺失")
    if identities([q["entity_id"] for q in items]) != rows.keys():
        raise _Missing("盘中快照名册未齐")
    capture = parse_timestamp(shot["captured_at"])
    extra = {"big_net_cny", "super_net_cny", "is_st", "tradable"}
    for q in items:
        key = q["entity_id"]
        row, bar = rows[key], rows[key].get("bar") or {}
        _check(extra <= q.keys() and "prior" not in q and type(q["tradable"]) is bool
               and type(q["is_st"]) is bool, "前哨需原始交易状态及大单净额")
        # Same 15-second quote/estimate contract. No EMA or previous ranking is consumed.
        _quote({k: v for k, v in q.items() if k not in extra} | {"prior": None}, row, capture, live.get(key))
        for k in ("big_net_cny", "super_net_cny"):
            _check(abs(_need(_number(q[k]), "缺大单原件")) <= q["amount_cny"], "大单净额超出当日成交额")
        if any(bar.get(k) is None for k in ("upper_limit", "limit_pct", "open", "high", "low", "volume")) or not row.get("amount"):
            raise _Missing("缺收盘价量及限幅核对原件")
        _check(q["upper_limit_cny"] == _positive(bar["upper_limit"]) and q["limit_pct"] == _positive(bar["limit_pct"])
               and q["open_cny"] == _positive(bar["open"]) and q["high_cny"] <= _positive(bar["high"])
               and q["low_cny"] >= _positive(bar["low"]) and q["volume_shares"] <= _positive(bar["volume"])
               and q["amount_cny"] <= _positive(row["amount"]), "盘中记录与收盘价量冲突")
        if key in last:
            old = last[key]
            _check(parse_timestamp(old["source_time"]) <= parse_timestamp(q["source_time"])
                   and old["high_cny"] <= q["high_cny"] and old["low_cny"] >= q["low_cny"]
                   and old["amount_cny"] <= q["amount_cny"] and old["volume_shares"] <= q["volume_shares"]
                   and (old["source_time"] != q["source_time"] or old == q), "前哨快照倒序或同刻冲突")
        last[key] = q
    return items


def _history(histories, key, capture, day, prior):
    bars = [b for b in histories.get(key, []) if b["trade_date"] < day][-25:]
    if len(bars) < 4:
        raise _Missing("缺相邻四日盘前连板核验")
    expected, following = _previous(day), _positive(prior)
    for b in reversed(bars):
        _check(b["trade_date"] == expected and b["entity_id"] == key and _positive(b["close"]) == following
               and parse_timestamp(b["as_of"]) <= capture, "前哨历史跨股、含未来数据或不连续")
        expected, following = _previous(expected), _positive(b["prior"])
    return bars


def _alerts(run, raw, rows, sealed, histories, session, auction):
    _check(isinstance(raw, dict) and raw.keys() == {"start", "scans"}, "前哨快照字段不符")
    if raw["start"] not in ("cold-open", "cold-continuous"):
        raise _Missing("前哨缺冷启动证明或依赖已学习的推送强度及历史冷却状态")
    if raw["start"] == "cold-open":
        opening = _opening(run, rows, sealed, auction, histories, session)
    else:
        _check(auction is None, "同批已有竞价，不能忽略盘前采集")
        opening = []
    shots = sequence(raw["scans"])
    if not shots:
        raise _Missing("缺连续竞价快照")
    live = {r["entity_id"]: r for r in session["rows"]} if session else {}
    day = run["trade_date"]
    timeline, prior, momentum, last = deque(maxlen=20), {}, {}, {}
    entered, warned, rushed, sectors = set(), set(), set(), set()
    seen = defaultdict(dict)
    previous, prev_time, cool = None, None, {}
    vetoed = set()

    def record(kind, key):
        timeline.appendleft(dict(entity_id=key, kind=kind, at=stamp, known_at=stamp))

    for shot in shots:
        _check(isinstance(shot, dict) and shot.keys() == {"captured_at", "quotes"}, "前哨采集批次字段不符")
        stamp = shot["captured_at"]
        now = parse_timestamp(stamp)
        _check(now.astimezone(CHINA).date().isoformat() == day and (prev_time is None or prev_time < now)
               and market_phase(now) in ("上午连续竞价", "下午连续竞价"), "前哨快照跨日、重复或非连续竞价")
        prev_time = now
        quotes = _check_scan(shot, rows, live, last)
        boards = {q["entity_id"]: q["seal_shares"]*_number(q["price_cny"]) for q in quotes if q["seal_shares"]}
        if not boards:
            continue
        if previous is not None:
            fresh = [k for k in boards if k not in previous and k not in entered and boards[k] >= 50000000]
            for key in sorted(fresh, key=boards.get, reverse=True)[:3]:
                record("seal", key)
                entered.add(key)
        previous = set(boards)
        ready = []
        for q in quotes:
            key = q["entity_id"]
            if key not in prior:
                prior[key] = _history(histories, key, now, day, rows[key]["prior"])
            if (q["is_st"] or not q["tradable"] or re.search(r"^(?:S\*?ST|\*+\s*ST|ST)|退市", q["name"].strip(), re.I)
                    or all((_positive(b["close"])/_positive(b["prior"])-1)*100 >= _number(q["limit_pct"])-Fraction(1, 2)
                           for b in prior[key][-4:])):
                vetoed.add(key)
                continue
            if key not in rushed and (key not in cool or now-cool[key] >= timedelta(minutes=30)):
                ready.append(q)
        for q in ready:
            key = q["entity_id"]
            gap = _number(q["limit_pct"]) - _number(q["pct"])
            if Fraction(3, 10) < gap <= Fraction(5, 2) and q["main_net_cny"] > 0 and q["amount_cny"] > 100000000:
                if key not in momentum:
                    momentum[key] = _momentum(prior[key], q)
                if momentum[key]:
                    record("rush", key)
                    rushed.add(key)
                    cool[key] = now
        for q in ready:
            key = q["entity_id"]
            fast = q["speed_pct"] > 2
            flow = q["main_pct"] > Decimal(".3") or max(q[k] for k in ("main_net_cny", "big_net_cny", "super_net_cny")) > 0
            if (key not in warned and key not in rushed and q["float_cap_cny"] >= 4000000000
                    and 3 <= q["pct"] <= Decimal("6.5") and q["limit_pct"]-q["pct"] >= 3
                    and q["amount_cny"] >= 150000000 and q["speed_pct"] > 0 and (fast or flow)):
                record("surge", key)
                warned.add(key)
                cool[key] = now
        # A sector event also occupies a slot in the original twenty-event log.
        for key in boards:
            sector = rows[key]["sector"]
            seen[sector].setdefault(key, now)
            if sector not in sectors and sum(now-t < timedelta(minutes=10) for t in seen[sector].values()) >= 3:
                sectors.add(sector)
                timeline.appendleft(None)
    return opening + [e for e in timeline if e], sorted(vetoed)


def preseal_projection(run, packet, *, member, histories=None, session=None, auction=None):
    """These retrospective triggers never authorise or imply delivery."""
    if packet is None:
        return {}, {}
    extra = {}
    if "snapshots" in packet["payload"]:
        try:
            data, rows, sealed = _need(market_receipt(run, packet, ("snapshots",)), "缺完整原始前哨快照")
            events, vetoed = _alerts(run, data["snapshots"], rows, sealed, histories or {}, session, auction)
            extra = dict(triggers=events, risk_veto=vetoed)
        except _Missing as exc:
            return missing(_NAME, run, str(exc))
    else:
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
    if extra:
        ratio = "冷启动快照复算，仅回顾触发，未外发。" + ratio
    return projection(_NAME, results, member, f"{ratio}。列表包含未封板及仅记录封板的证券",
                      warned_count=hits, sealed_count=len(sealed), **extra)
