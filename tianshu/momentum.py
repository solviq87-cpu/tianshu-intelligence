"""Reconstruct one frozen continuous-auction scan, never a live buy signal.

V6_BO @ 9afcee50a5de318aa48b6bfa10e152120ec534f1
server.js 324, 3946–50, 4921–39, 4959–66, 5642–43, 5908, 7589–93,
7654–80, 7711–17, 15514–15685, 16049–70. analysis.js 51–55, 82,
326–338, 1569–1679. src/core/quote-observation-view.js 154–236.

The importer verifies licensing, original source order and evidence provenance.
The final daily roster and seals are reconciled separately by market_receipt.
Only observed intraday inputs and earlier bars enter the ranking.
"""

from collections import Counter
from datetime import timedelta
from fractions import Fraction
from math import exp, log10
import re

from contracts.daily_eligibility import warning_name
from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _quote_number
from .facts import _check, _previous, _text
from .auction import _Missing, _adjust, _need, _ordered, _points, smooth_score
from .candidate_scan import MissingScan, intraday_scan, observed_bar
from .daily_patterns import _count, _number, _positive
from .market import check_exact_amount
from .pool_receipt import identities, market_receipt, missing, projection, reviewed_members, sequence
from .reserve import _reported_pct
from .session import MOMENTUM_FIELDS, market_phase
from .system_picks import _published
from .wash import _rounded


_NAME = "盘中动量"
_MAIN = re.compile(r"(?:SH:stock:60|SZ:stock:00)[0-9]{4}")
_GEM = re.compile(r"SZ:stock:30[0-9]{4}")
_METHODS = ("vendor-order-size-estimate", "vendor-active-order-estimate")
_VALUES = ("price_cny", "reference_close_cny", "open_cny", "high_cny", "low_cny", "volume_shares",
           "limit_pct", "upper_limit_cny", "seal_shares", "pct", "speed_pct", "turnover_pct",
           "amount_cny", "float_cap_cny", "main_net_cny", "main_pct")
_STAMP = {"source_time", "received_time", "evidence_ref", "method"}


def _fields(obj, keys):
    _check(isinstance(obj, dict) and obj.keys() == keys, "动量原件字段不符")


def _recent(item, capture):
    source, receipt = (parse_timestamp(item[k]) for k in ("source_time", "received_time"))
    _check(source <= receipt <= capture and _text(item["evidence_ref"]), "报价、资金时点或原件凭据冲突")
    if (capture - source > timedelta(seconds=15) or market_phase(source) != market_phase(capture)
            or item["method"] not in _METHODS):
        raise _Missing("缺同阶段十五秒内实报行情或可分析的资金估算原件")
    return source


def _quote(item, row, capture, live):
    _fields(item, _STAMP | {"entity_id", "name", "sector", "prior", *_VALUES})
    at = _recent(item, capture)
    if any(item[k] is None for k in _VALUES):
        raise _Missing("盘中涨幅、涨速、量价、资金、实报市值或封板依据不足")
    for k in _VALUES:
        _quote_number(item[k])
    price, ref, cap, upper, op, high, low, amount = (
        _positive(item[k]) for k in ("price_cny", "reference_close_cny", "float_cap_cny", "upper_limit_cny",
                                     "open_cny", "high_cny", "low_cny", "amount_cny"))
    shares, queue = _count(item["volume_shares"]), _count(item["seal_shares"])
    _check(item["name"] == row["name"] and item["sector"] == row["sector"] and _text(row["sector"])
           and ref == _positive(row["prior"]), "盘中名册、行业或前收冲突")
    _check(low <= min(op, price) <= max(op, price) <= high <= upper and low*shares <= amount <= high*shares
           and (not queue or price == upper), "盘中不复权价、成交额、股数或封单冲突")
    # A scan declares actual shares and yuan. Never reconstruct these numbers from display lots.
    check_exact_amount((item[k] for k in ("open_cny", "high_cny", "low_cny", "price_cny")), shares, amount)
    limit = _positive(item["limit_pct"])
    _check(abs(upper - ref * (1 + limit/100)) <= Fraction(1, 200)
           and _reported_pct(_number(item["pct"]), (price/ref - 1)*100), "盘中涨幅或限价不符")
    net, main = _number(item["main_net_cny"]), _number(item["main_pct"])
    _check(abs(net) <= amount and abs(main) <= 100 and _reported_pct(main, net*100/amount)
           and item["turnover_pct"] >= 0, "主力净额、占比、换手或成交额冲突")
    if live and live.get("source_time") and parse_timestamp(live["source_time"]) == at:
        if not live.get("price") or live.get("status") == "冲突":
            raise _Missing("同刻盘中证据无法核对")
        relay = live.get("relay") or {}
        _check(live.get("kind") == "trade" and _positive(live["price"]) == price
               and _positive(live["prior"]) == ref and live["name"] == row["name"]
               and live["sector"] == row["sector"] and relay.get("seal_shares", queue) == queue
               and relay.get("sealed", bool(queue)) == bool(queue)
               and _number(relay.get("amount_cny", item["amount_cny"])) == amount, "同刻盘中原件冲突")
    return _rounded(float(cap) / 1e8, 1)


def momentum_prefilter(item, board, cap_yi):
    """Original gates on a verified quote. Never derive speed from a different feed."""
    key = item["entity_id"]
    gem = bool(_GEM.fullmatch(key))
    main = bool(_MAIN.fullmatch(key))
    checks = ((board in ("all", "main") and main or board in ("all", "gem") and gem, "不在原扫描板块"),
              (not (warning_name(key, item["name"]) or re.search(r"^S|^\*ST|退", item["name"], re.I)),
               "简称触发排除"),
              (2 <= item["pct"] < 8, "涨幅不在 2% 至不足 8%"),
              (item["speed_pct"] >= 0, "涨速为负"),
              (2 <= item["turnover_pct"] <= 15, "换手不在 2% 至 15%"),
              (item["amount_cny"] >= 200_000_000, "成交不足两亿"),
              (not cap_yi or cap_yi >= 35, "流通市值不足三十五亿"))
    reasons = [message for passed, message in checks if not passed]
    return dict(hit=not reasons, reasons=reasons or ["原盘中量价初筛通过，尚非入池"])


def _sector_order(data, quotes, capture):
    sectors = _need(sequence(data["sectors"]), "缺盘中完整板块资金原件")
    codes, values = set(), {}
    for sector in sectors:
        _fields(sector, _STAMP | {"name", "code", "main_net_cny"})
        _recent(sector, capture)
        name, code = sector["name"], sector["code"]
        _check(_text(name) and name not in values and _text(code) and code not in codes, "板块名称或代码重复")
        codes.add(code)
        values[name] = float(_quote_number(_need(sector["main_net_cny"], "板块资金缺失")))
    if any(q["sector"] not in values for q in quotes.values()):
        raise _Missing("原行业未在同刻板块资金原件中核齐")
    order = sorted(values, key=values.get, reverse=True)
    sealed = identities(_need(sequence(data["scan_seals"]), "缺同刻全量封板名单"))
    _check(sealed == {key for key, q in quotes.items() if q["seal_shares"] and "退" not in q["name"]},
           "同刻封板名单与实报限价、封单不符")
    return order, values, Counter(quotes[key]["sector"] for key in sealed)


def _pool(data, rows, quotes, capture):
    """Absence is only proven by a reconciled, dated candidate publication."""
    stages = _need(sequence(data["stages"]), "缺盘中原候选全量阶段")
    observed, basic = {}, []
    for item in stages:
        _fields(item, {"entity_id", "stage", "evidence_ref", "known_at"})
        stamp = parse_timestamp(item["known_at"])
        _check(stamp <= capture and stamp.astimezone(CHINA).date() == capture.astimezone(CHINA).date(),
               "原候选状态跨日或含未来证据")
        basic.append({k: v for k, v in item.items() if k != "known_at"})
        observed[item["entity_id"]] = stamp
    published = _need(_published(basic, rows), "缺每股原阶段或原件依据")
    records = _ordered(data["candidates"], published.keys())
    _check(len(records) <= 50, "超过原终选发布数")
    result = {}
    for item in records:
        _fields(item, {"entity_id", "evidence_ref", "quote_at", "price_cny", "score", "profit_pct", "zt90"})
        key = item["entity_id"]
        at = parse_timestamp(item["quote_at"])
        price = _positive(item["price_cny"])
        _check(item["evidence_ref"] == published[key] and price and at <= observed[key]
               and at.astimezone(CHINA).date() == capture.astimezone(CHINA).date()
               and (at != parse_timestamp(quotes[key]["source_time"]) or price == quotes[key]["price_cny"]),
               "候选归档与同刻原件冲突")
        score, profit = (_number(item[k]) for k in ("score", "profit_pct"))
        count = _count(item["zt90"])
        if None in (score, profit, count):
            raise _Missing("候选原分、获利盘或九十日涨停数缺证")
        _check(all(0 <= v <= 100 and (v*10).denominator == 1 for v in (score, profit))
               and count <= 90, "原候选统计超出范围")
        result[key] = float(score), float(profit), count
    return result


def _tie_break(candidate, main, count, gap, turn):
    """The source multiplies the logistic by 100 BEFORE applying [5,97]."""
    score, profit, n = candidate if candidate is not None else (50, 50, 0)
    logit = -2.6 + .028*score + .055*min(main, 20) + .02*min(profit, 95)
    logit += .35*min(n, 5)
    logit += .22*min(count, 8)
    logit -= .28*max(gap, 0)
    if 3 <= turn <= 20:
        logit += .3
    # Turnover above 35 cannot pass the preceding <=15 gate.
    return int(_rounded(min(97., max(5., (1 / (1 + exp(-logit)))*100)), 0))


def _rank(item, cap_yi, heat, candidates, stamp, *, provisional=False):
    order, values, seals = heat
    name = item["sector"]
    count = seals[name]
    if (not count and len(order) > 25 and values[order[24]] == values[order[25]] == values[name]):
        raise _Missing("第二十五名板块资金并列，原区域排序未获核实")
    pct, speed, turn, amount, main = (float(item[k]) for k in
                                     ("pct", "speed_pct", "turnover_pct", "amount_cny", "main_pct"))
    limit = 20 if _GEM.fullmatch(item["entity_id"]) else 10
    if item["limit_pct"] != limit:
        raise _Missing("适用限幅不符合原主板或创业板规则")
    gap = _rounded(limit - pct, 1)
    points = min(22, (pct-2)*4) + min(18, speed*10)
    points += 6 if turn < 3 else 12 if turn <= 10 else 8
    points += min(12, log10(amount/1e8)*6)
    points += min(18, max(0, main*1.2))
    points += 15 if count else 10 if name in order[:25] else -5
    points += min(8, max(0, (8-gap)*1.5)) if gap > 0 else 0
    raw = _points(points - 4*(cap_yi > 500))
    prior = _need(item["prior"], "缺共享平滑上次写入或原空历史证明")
    smoothed = smooth_score(raw, item["entity_id"], stamp, prior)
    # The earlier candidate publication affects only a secondary sort.
    # Null means unknown, never an assertion that no stock was a candidate.
    tie, note = None, "未用候选同分项"
    if candidates is not None:
        candidate = candidates.get(item["entity_id"])
        tie = _tie_break(candidate, main, count, gap, turn)
        source = "原候选归档" if candidate is not None else "原阶段证实非候选，依原中性项"
        if provisional:
            source = "同批原始量价资金复算，未收盘" if candidate else "同批复算非候选，依原中性项，未收盘"
        note = f"同分排序值 {tie}（{source}，非实测概率）"
    sector = f"封板 {count} 只" if count else "资金前二十五" if name in order[:25] else "非资金前二十五"
    why = [f"涨幅 {pct}%，涨速 {speed}%，换手 {turn}%，成交 {amount/1e8:.2f} 亿元",
           f"主力净占比估算 {main}%，板块{sector}，距涨停 {gap} 个百分点",
           f"原分 {raw}，共享平滑后 {smoothed['score']}，{note}"]
    return smoothed["score"], tie, item["entity_id"], why


def _adjust_at_capture(data, top, rows, quotes, histories):

    day, stamp = data["trade_date"], data["captured_at"]
    selected, windows = [], {}
    for score, _, key, reasons in top:
        # Do not read the closing bar into any part of the scan.
        raw = (histories or {}).get(key, [])
        if raw and raw[-1]["trade_date"] == day:
            raw = raw[:-1]
        earlier = raw[-59:]
        if len(earlier) < 59:
            raise _Missing("入围证券缺五十九根此前完整交易日日线")
        next_day = day
        for bar in reversed(earlier):
            _check(bar["trade_date"] == _previous(next_day) and bar["entity_id"] == key
                   and parse_timestamp(bar["as_of"]) <= parse_timestamp(stamp)
                   and bar.get("price_basis", "unadjusted") == "unadjusted",
                   "历史日线不连续、跨股、跨价基或含未来记录")
            next_day = bar["trade_date"]
        q = quotes[key]
        price = q["price_cny"]
        current = observed_bar(q, day)
        windows[key] = [*earlier, current]
        at_scan = dict(entity_id=key, price=price, prior=current["prior"], amount=current["amount"],
                       turnover=current["turnover"])
        selected.append((score, at_scan, reasons + ["技术窗口末根仅使用扫描时已实报的部分日线"]))
    adjusted = _adjust(dict(trade_date=day, as_of=stamp), selected, windows)
    return [(rows[row["entity_id"]], reasons) for row, reasons in adjusted]


def momentum_ranking(data, rows, live, histories, filters):
    """One ranking for both the original time and subsequent reconciliation."""
    stamp, board, limit = data["captured_at"], data["board"], _count(data["max_items"])
    capture = parse_timestamp(stamp)
    _check(capture.astimezone(CHINA).date().isoformat() == data["trade_date"]
           and market_phase(capture) in ("上午连续竞价", "下午连续竞价")
           and board in ("all", "main", "gem") and limit and limit <= 50,
           "动量时点、原板块范围或展示数量不符")
    quotes, shortlist = {}, []
    for item in _ordered(data["quotes"], rows.keys()):
        key = item["entity_id"]
        cap = _quote(item, rows[key], capture, live.get(key))
        quotes[key] = item
        decision = momentum_prefilter(item, board, cap)
        filters.append(dict(signal_id=rows[key]["signal_id"], **decision))
        if decision["hit"]:
            shortlist.append((item, cap))
    heat = _sector_order(data, quotes, capture)
    receipt = data["candidates"]
    provisional = isinstance(receipt, dict) and "raw_scan" in receipt
    gap = "盘中平滑分并列，缺同刻候选阶段与同分排序依据"
    if provisional:
        _check(receipt.keys() == {"raw_scan"} and data["stages"] is None,
               "盘中同分复算不能同时提供已有扫描阶段或终榜")
        try:
            candidates = intraday_scan(receipt["raw_scan"], quotes, histories or {}, data["trade_date"], stamp)
        except MissingScan as exc:
            # No secondary ranking is needed when the applicable scores differ.
            candidates, gap = None, f"盘中平滑分并列，{exc}"
    else:
        candidates = None if data["stages"] is receipt is None else _pool(data, rows, quotes, capture)
    ranked = [_rank(item, cap, heat, candidates, stamp, provisional=provisional) for item, cap in shortlist]
    if candidates is None:
        ranked.sort(key=lambda t: -t[0])
        # Include a tie straddling the cut. A lower tie cannot affect the
        # subsequent chip/volume adjustment, which runs on the top only.
        if any(a[0] == b[0] for a, b in zip(ranked[:limit], ranked[1:])):
            raise _Missing(gap)
    else:
        ranked.sort(key=lambda t: (-t[0], -t[1]))
    results = _adjust_at_capture(data, ranked[:limit], rows, quotes, histories)
    return results, len(ranked)


def momentum_projection(run, packet, *, member, histories=None, session=None):
    """Research reconstruction using frozen or same-scan secondary sort evidence."""
    if packet is None:
        return {}, {}
    filters = []
    try:
        data, rows, _ = _need(market_receipt(run, packet, MOMENTUM_FIELDS, require_breadth=True),
                              "缺同批完整原件或事后对账")
        stamp, board, limit = data["captured_at"], data["board"], _count(data["max_items"])
        _check(parse_timestamp(stamp) < parse_timestamp(packet["source_time"]), "动量时点晚于对账时刻")
        live = {}
        if session:
            _check(all(run[k] == session[k] for k in ("trade_date", "batch_id", "mode")), "分时证据批次冲突")
            live = {r["entity_id"]: r for r in session["rows"]}
            _check(len(live) == len(session["rows"]), "同一分时证券重复")
        frozen = (session or {}).get("frozen_momentum")
        if frozen:
            # The store has verified identity, the raw inputs and the closing
            # reconciliation. Never grade that decision again with later bars.
            if frozen["count"] is None:
                raise _Missing(frozen["gap"])
            _check(rows.keys() == frozen["filters"].keys() and all(
                (row["name"], row["sector"], _positive(row["prior"])) ==
                (live[k]["name"], live[k]["sector"], _positive(live[k]["prior"])) for k, row in rows.items()),
                "动量原筛选与收盘名册不符")
            results = reviewed_members([(rows[e["entity_id"]], e["reasons"]) for e in frozen["entries"]],
                                       frozen, live)
            filters = [dict(signal_id=rows[k]["signal_id"], **result) for k, result in frozen["filters"].items()]
            count = sum(f["hit"] for f in filters)
        else:
            results, count = momentum_ranking(data, rows, live, histories, filters)
        return projection(_NAME, results, member,
                          f"{stamp} 连续竞价研究，先按共享平滑分和原同分项取前 {limit}，再按成交分布与量能调整",
                          prefilter=filters, captured_at=stamp, board=board, candidate_count=count)
    except _Missing as gap:
        values, status = missing(_NAME, run, str(gap))
        if filters:
            status[_NAME]["prefilter"] = filters
        return values, status
