"""Read-only filters on independently checked evidence. No eligibility changes.

Reference V6_BO @ 9afcee50a5de318aa48b6bfa10e152120ec534f1
public/nova/market.js 24–46, 980–997 (archived relay, second-board subset)
server.js 3424–3515, analysis.js 82, 474–519 (universe filters, sort keys).
"""

from fractions import Fraction
import re

from contracts.observation import parse_timestamp, validate_observation
from .daily_patterns import _all, _bars, _fmt, _near_limit, _number, _one_decimal, _positive


RELAY_FIELDS = ("archive", "level", "target_level", "sector", "market_height", "reasons",
                "valid_from", "valid_until", "revoked_at")
_FIELDS = frozenset(("entity_id", "trade_date", "batch_id", "upstream", "known_at", "evidence_ref", *RELAY_FIELDS))
_DESCRIPTIONS = {
    "一进二": "原首板次日候选归档，与当日收盘核对，仅供研究",
    "连板接力": "原接力候选归档，与当日封板和板块梯队核对，仅供研究",
    "二进三": "沿用同批接力候选，仅取二板且原目标为三板或未载明的记录",
}


def _text(value):
    return isinstance(value, str) and value.strip() == value and bool(value) and value.isprintable()


def _level(x):
    return type(x) is int and 1 <= x < 2**53


def _read_review(packet, run, rows):
    # The caller binds the permitted original source and evidence reference.
    # A selection flag, score, or model recommendation cannot substitute for it.
    validate_observation(packet)
    p = packet["payload"]
    entity = packet["entity_id"]
    if (packet["quality"] != "available" or set(p) != _FIELDS or entity not in rows
            or p["entity_id"] != entity or p["sector"] != rows[entity]["sector"]
            or any(p[k] != run[k] for k in ("trade_date", "batch_id"))
            or p["archive"] not in ("relay", "first")
            or not all(_text(p[k]) for k in ("evidence_ref", "upstream", "sector"))
            or not isinstance(p["reasons"], list) or not p["reasons"] or not all(map(_text, p["reasons"]))):
        raise ValueError("原接力归档缺少有效来源、理由或同批同股证明")
    n, target = p["level"], p["target_level"]
    if (not _level(n) or not _level(p["market_height"]) or n > p["market_height"]
            or (p["archive"] == "first") != (n == 1)
            or target is not None and (not _level(target) or target <= n or n == 1 and target != 2)):
        raise ValueError("原接力归档板次、目标或市场高度矛盾")
    close = parse_timestamp(run["trade_date"] + "T15:00:00+08:00")
    cutoff = parse_timestamp(run["as_of"])
    source, received = (parse_timestamp(packet[k]) for k in ("source_time", "received_time"))
    known, start, end = (parse_timestamp(p[k]) for k in ("known_at", "valid_from", "valid_until"))
    replay = run["mode"] == "historical" and "verified_at" in run
    if (not close <= source <= known <= cutoff or not close <= start < end
            or received > (parse_timestamp(run["verified_at"]) if replay else known)):
        raise ValueError("归档来源、可知、接收或观察窗口时刻冲突")
    if p["revoked_at"] is not None:
        if not close <= parse_timestamp(p["revoked_at"]) <= known:
            raise ValueError("归档撤销时间不在可知范围")
        return p, "原归档已撤销"
    if cutoff < start:
        return p, "未到原观察窗口"
    return p, "原观察窗口已失效" if cutoff >= end else None


def _board(row, item, cutoff):
    # The upstream session has already validated the limit, seal chronology,
    # breaks, ladder and the close price against the independent daily row.
    if not item or item.get("kind") != "close" or not item.get("price") or item.get("_streak_conflict"):
        return None
    if item.get("valid_until") and parse_timestamp(item["valid_until"]) <= cutoff:
        return None
    relay = item.get("relay") or {}
    if relay.get("sealed") is False and relay.get("confirmed_close") is not True:
        return 0
    if relay.get("confirmed_close") is not True or relay.get("sealed") is not True:
        return None
    n = relay.get("streak")
    if (not _level(n) or type(relay.get("previous_streak")) is not int or relay["previous_streak"] != n - 1
            or not _level(relay.get("sector_streak")) or relay["sector_streak"] < n
            or row.get("amount") is not None
            and _positive(relay.get("amount_cny")) != _number(item.get("_auction_cny", row["amount"]))):
        raise ValueError("归档与已核连板、板块梯队或成交额冲突")
    return n


def _relay_conflict(run, key, level, window):
    """Use the same verified contiguous bars for published and recomputed ladders."""
    height = (run.get("rotation_evidence") or {}).get("previous_streaks", {}).get(key)
    if height not in (None, level - 1):
        return "接力与前日梯队冲突"
    for offset, prior in enumerate(reversed(window[-level-1:-1]), 1):
        if prior.get("upper_limit") is not None:
            sealed = _positive(prior["close"]) == _positive(prior["upper_limit"])
            if sealed != (offset < level):
                return "接力板次与同库相邻交易日的收盘限价不符"
    return None


def relay_projections(run, session, packets, member, *, histories=None):
    """Project original receipts only. Missing rows never imply failed selection."""
    if not isinstance(packets, (list, tuple)):
        raise ValueError("原接力归档须按证券提供")
    if not packets:
        return {}, {}
    rows = {r["entity_id"]: r for r in run["rows"]}
    archive = {}
    heights = set()
    for packet in packets:
        p, inactive = _read_review(packet, run, rows)
        if p["entity_id"] in archive:
            raise ValueError("原接力归档重复")
        archive[p["entity_id"]] = p, inactive
        heights.add(p["market_height"])
    if len(heights) != 1:
        raise ValueError("同批市场高度冲突")
    height = heights.pop()
    cutoff = parse_timestamp(run["as_of"])
    observations = {r["entity_id"]: r for r in session["rows"]} if session else {}
    levels = {key: _board(row, observations.get(key), cutoff) for key, row in rows.items()}
    for key, level in levels.items():
        if level and observations[key]["relay"]["sector_streak"] > height:
            raise ValueError("市场高度低于同批板块高度")
    names = set()
    projected = []
    for key, (p, inactive) in archive.items():
        n = p["level"]
        if levels[key] is not None and levels[key] != n:
            raise ValueError("原接力板次与收盘确认冲突")
        row = rows[key]
        if n == 1:
            names.add("一进二")
        else:
            names.update(("连板接力", "二进三"))
        why = [f"原归档 {n} 板，市场最高 {height} 板", *p["reasons"]]
        if levels[key] is None:
            inactive = inactive or "缺有效收盘封板或报价已失效"
        else:
            if conflict := _relay_conflict(run, key, n, (histories or {}).get(key) or ()):
                raise ValueError(conflict)
            board = observations[key]["relay"]
            why.append(f"首封 {board['first_at']}，开板 {board['breaks']} 次，板块最高 {board['sector_streak']} 板")
            if observations[key].get("status") == "风险拦截" or row["status"] == "blocked":
                inactive = inactive or "风险否决"
        if inactive:
            why.append(inactive)
        item = member(row, why)
        item.update(formal=False, active=inactive is None,
                    **{k: p[k] for k in ("level", "target_level", "valid_from", "valid_until", "revoked_at")})
        projected.append(item)

    values, details = {}, {}
    for name in names:
        def relevant(n):
            return n == 1 if name == "一进二" else n == 2 if name == "二进三" else n >= 2

        subset = [r for r in projected if relevant(r["level"])
                  and (name != "二进三" or r["target_level"] in (None, 3))]
        gaps = sum(n is None or relevant(n) and (key not in archive or archive[key][1] is not None)
                   for key, n in levels.items())
        values[name] = [r for r in subset if r["active"]], gaps
        details[name] = dict(reason=_DESCRIPTIONS[name], inactive=[r for r in subset if not r["active"]])
    return values, details


def scan_prefilter(row, history, features, *, trade_date, as_of):
    """Original pre-model filters. A pass here does not enter the scan pool."""
    cutoff = parse_timestamp(as_of) if isinstance(as_of, str) else as_of
    bars = _bars(history or [], row, trade_date, cutoff)
    cap = _positive((features or {}).get("float_cap_cny"))
    if not _all(bars, 20, "pct") or len(bars) < 25 or not bars[-1]["limit_pct"] or not cap:
        return dict(hit=None, reasons=["缺 25 根日线、近 20 日适用前收、当日限幅或流通市值"])
    minimum = min(b["pct"] for b in bars[-20:])
    cap_yi = _one_decimal(cap / 100_000_000)
    reasons = [f"近 20 日最低单日涨幅 {_fmt(minimum)}%，流通市值 {cap_yi} 亿元"]
    if re.search(r"^S|^\*ST|退", row["name"], re.IGNORECASE):
        reasons.append("名称含原扫描排除标记")
    if bars[-1]["close"] < 2:
        reasons.append("收盘价低于 2 元")
    if _near_limit(bars[-1:], Fraction(1, 2))[0]:
        reasons.append("距适用涨停幅度不足或等于 0.5 个百分点")
    if cap_yi < 50:
        reasons.append("按原口径流通市值不足 50 亿元")
    if minimum <= -7:
        reasons.append("近 20 日出现单日跌幅达到 7%")
    passed = len(reasons) == 1
    if passed:
        reasons.append("仅通过原初筛，仍需全市场对账及原模型证据")
    return dict(hit=passed, reasons=reasons)


def scan_order(predictions):
    """Sort already verified model pairs, never derive probabilities or membership.

    Input order must be the original scan order. Each row has an existing
    signal_id and probability/base_rate as proportions (not percentages).
    """
    ranked = {}
    for record in predictions:
        signal = record["signal_id"]
        p, base = (_number(record[k]) for k in ("probability", "base_rate"))
        if (not _text(signal) or signal in ranked or p is None or base is None
                or not 0 <= p <= 1 or not 0 <= base <= 1):
            raise ValueError("原模型身份、概率或基线缺失、重复或越界")
        chance = float(p) * 100
        ranked[signal] = _one_decimal(chance - float(base) * 100), _one_decimal(chance)
    return sorted(ranked, key=ranked.get, reverse=True)
