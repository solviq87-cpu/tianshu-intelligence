"""Rank one verified publication or reconstruct it from raw observations.

V6_BO @ 9afcee50a5de318aa48b6bfa10e152120ec534f1
public/nova/market.js 870–881, 998–1059 and system-picks.mjs 3–6, 25–67
src/core/dashboard-view.js 407–426, server.js 5553–5607, 5852–5908
src/core/candidate-scan-coverage.js 220–302.
"""

from contracts.daily_eligibility import warning_name
from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import CHINA
from .daily_patterns import _fmt, _number, _positive
from .facts import _bound_payload, _check, _text
from .pool_receipt import identities, market_receipt, missing, projection, sequence
from .shortline import SHORTLINE_FIELDS
from .candidate_scan import MissingScan, rebuild


SYSTEM_PICKS_FIELDS = ("stages", "candidates")
_NAME = "系统精选"
_FLAGS = ("can_open", "risk_blocked", "source_confirmed", "tradable", "evidence_complete")
_CANDIDATE = {"entity_id", "name", "trade_date", "quote_at", "price_cny", "known_at",
              "score", "paths", "evidence_ref", *_FLAGS}
_PATHS = {"温和连阳", "高换手", "涨停基因", "碎阳向上", "低位启动", "MACD水上金叉", "周线金叉",
          "横盘放量", "筹码峰<11%", "主力吸筹", "大单流入"}


def _published(stages, rows):
    # 'excluded' needs a verified first-fail reason or ranking cut. An absent
    # quote, skipped score or unknown exclusion instead belongs to 'missing'.
    _check(all(isinstance(s, dict) and s.keys() == {"entity_id", "stage", "evidence_ref"}
               and s["stage"] in ("excluded", "scored", "published", "missing") for s in stages),
           "原扫描阶段不符")
    covered = identities([s["entity_id"] for s in stages])
    _check(covered <= rows.keys(), "扫描证券不在本批行情")
    if covered != rows.keys() or any(s["stage"] == "missing" or not _text(s["evidence_ref"]) for s in stages):
        return None
    return {s["entity_id"]: s["evidence_ref"] for s in stages if s["stage"] == "published"}


def _check_order(run, shortline, order, sealed):
    if shortline is None:
        return True
    receipt = market_receipt(run, shortline, SHORTLINE_FIELDS)
    if receipt is None or (items := sequence(receipt[0]["candidates"])) is None:
        return False
    _check(receipt[2] == sealed, "短线信号与系统精选的涨停池不同")
    _check(all(isinstance(item, dict) and item.keys() == {"entity_id", "streak"} for item in items)
           and [item["entity_id"] for item in items] == order, "短线信号与系统精选的终选证券或发布顺序不同")
    return True


def _original(entry, row, day, source, ref):
    _check(entry["name"] == row["name"] and entry["trade_date"] == day
           and entry["evidence_ref"] == ref, "原候选证券、交易日或发布凭据冲突")
    close = parse_timestamp(day + "T15:00:00+08:00")
    stamp = parse_timestamp(entry["quote_at"])
    known = parse_timestamp(entry["known_at"])
    _check(stamp == parse_timestamp(row["source_time"]) and close <= stamp <= known <= source
           and known.astimezone(CHINA).date().isoformat() == day
           and _positive(entry["price_cny"]) == _positive(row["price"]), "原终选价格、报价或获知时间冲突")
    score, paths = _number(entry["score"]), entry["paths"]
    _check(score is None or 0 <= score <= 100 and (score * 10).denominator == 1, "原候选分值不符")
    _check(paths is None or isinstance(paths, list) and all(isinstance(p, str) and p in _PATHS for p in paths)
           and len(paths) == len(set(paths)), "非原候选路径或重复命中")
    _check(all(entry[k] is None or type(entry[k]) is bool for k in _FLAGS), "风险或可开资格须为明确判定")
    if score is None or paths is None or any(entry[k] is None for k in _FLAGS):
        return None
    # A present, empty list is affirmative evidence of no recorded path.
    if (not paths or entry["risk_blocked"] or not entry["can_open"] or not entry["source_confirmed"]
            or not entry["tradable"] or not entry["evidence_complete"]
            or warning_name(row["entity_id"], row["name"])):
        return False, score
    return True, score


def _earlier_preselection(run, packet, rows, original):
    """Audit a separately frozen publication. Never infer it from a later scan."""
    from .session import market_phase

    validate_observation(original)
    if original["quality"] != "available":
        return None
    start = parse_timestamp(run["trade_date"] + "T00:00:00+08:00")
    cutoff = parse_timestamp(packet["source_time"])
    data = _bound_payload(original, run, "CN:market:A", ("mode", "stages", "preselection"),
                          start, cutoff, cutoff, False)
    _check(original["source"] == packet["source"] and data["upstream"] == packet["payload"]["upstream"]
           and data["mode"] == run["mode"] and parse_timestamp(data["known_at"]) < cutoff
           and parse_timestamp(data["known_at"]).astimezone(CHINA).date().isoformat() == run["trade_date"],
           "原预选来源、用途或形成时点不符")
    stages, items = sequence(data["stages"]), sequence(data["preselection"])
    if stages is None or items is None or (published := _published(stages, rows)) is None:
        return None
    fields = {"entity_id", "name", "quote_at", "price_cny", "evidence_ref"}
    _check(len(items) <= 12 and all(isinstance(i, dict) and i.keys() == fields for i in items)
           and identities([i["entity_id"] for i in items]) == published.keys(),
           "预选须与完整逐股阶段一致，不接收评分或连板结论")
    source = parse_timestamp(original["source_time"])
    for item in items:
        key = item["entity_id"]
        row = rows[key]
        quote = parse_timestamp(item["quote_at"])
        price, bar = _positive(item["price_cny"]), row.get("bar") or {}
        phase = market_phase(quote)
        _check(item["name"] == row["name"] and item["evidence_ref"] == published[key]
               and start <= quote <= source and price
               and phase in ("开盘撮合", "上午连续竞价", "下午连续竞价", "收盘及盘后")
               and (phase != "开盘撮合" or price == _positive(bar.get("open")))
               and (phase != "收盘及盘后" or price == _positive(row["price"])),
               "原预选与同批证券、报价、日期或逐股凭据冲突")
        if bar.get("low") is None or bar.get("high") is None:
            return None
        _check(_positive(bar["low"]) <= price <= _positive(bar["high"]), "原预选报价超出同股当日区间")
    return dict(items=items, known_at=data["known_at"])


def scan_receipt(run, packet):
    receipt = market_receipt(run, packet, ("raw_scan",), require_breadth=True)
    if receipt and any(parse_timestamp(row["source_time"]) > parse_timestamp(packet["source_time"])
                       for row in receipt[1].values()):
        raise ValueError("初筛原始行情晚于扫描时点")
    return receipt


def compute_scan(run, packet, histories, *, frontier=None):
    receipt = scan_receipt(run, packet)
    if receipt is None:
        return {"missing": "缺原始扫描的同批完整市场对账"}
    data, rows, sealed = receipt
    raw = data["raw_scan"]
    prior = raw.get("preselection_state") if isinstance(raw, dict) else None
    if isinstance(prior, dict):
        raw = {k: v for k, v in raw.items() if k != "preselection_state"}
    try:
        result = rebuild(run, raw, rows, sealed, histories, frontier)
    except MissingScan as exc:
        return {"missing": str(exc)}
    if isinstance(prior, dict):
        result["preselection"] = _earlier_preselection(run, packet, rows, prior)
    return result


def _computed(run, scan, member):
    if "missing" in scan:
        return missing(_NAME, run, scan["missing"])
    rows = {r["entity_id"]: r for r in run["rows"]}
    mode = "同批次日涨幅模型" if scan["model_state"] == "up3-only" else "冷启动"
    eligible = []
    for item in scan["published"]:
        key = item["entity_id"]
        row = rows[key]
        risk = row.get("risk") or []
        # An unknown review cannot be inferred from a successful technical scan.
        if (len(risk) != 3 or {r[0] for r in risk} != {"市场", "板块", "公告"}
                or any(r[1] not in ("clear", "block") for r in risk)):
            return missing(_NAME, run, "缺市场、板块或公告风险核验")
        if not item["paths"] or any(r[1] == "block" for r in risk):
            continue
        eligible.append((-item["score"], key[-6:], row, [f"{mode}综合分 {item['score']}",
                         f"八字 {item['gate_tenths']/10:.1f}，{item['stage']}", *item["paths"]]))
    eligible.sort(key=lambda x: x[:2])
    return projection(_NAME, [(row, why) for _, _, row, why in eligible[:3]], member,
                      f"由同批原始量价、资金和板块复算，{mode}，无路径加权。仅供研究",
                      scan=scan["scored"], publication=[c["entity_id"] for c in scan["published"]])


def system_picks_projection(run, packet, *, member, shortline=None, scan=None):
    """Use only licensed and independently audited, per-security source evidence.

    Each published reference binds the original score, paths and consolidated
    vetoes. Never accept a daily ensemble score, a preselection or close-watch
    fallback. Existing local risk status remains separate from source vetoes.
    """
    if packet is None:
        return {}, {}
    if scan is not None:
        return _computed(run, scan, member)
    receipt = market_receipt(run, packet, SYSTEM_PICKS_FIELDS, require_breadth=True)
    if receipt is None:
        return missing(_NAME, run, "缺当日全体名册与同批原件")
    p, rows, sealed = receipt
    stages, candidates = sequence(p["stages"]), sequence(p["candidates"])
    if stages is None or candidates is None:
        return missing(_NAME, run, "缺完整扫描阶段或原终选发布名单")
    published = _published(stages, rows)
    if published is None:
        return missing(_NAME, run, "未取得所有证券的原筛选、排除或评分证据")
    _check(len(candidates) <= 50 and all(isinstance(c, dict) and c.keys() == _CANDIDATE for c in candidates),
           "原候选字段不完整或超过终选上限")
    order = [c["entity_id"] for c in candidates]
    _check(identities(order) == published.keys() and len({k[-6:] for k in order}) == len(order),
           "原终选发布名单与逐股阶段不符或有同码歧义")
    if not _check_order(run, shortline, order, sealed):
        return missing(_NAME, run, "同批短线终选发布顺序缺证")
    source = parse_timestamp(packet["source_time"])
    qualified = []
    for entry in candidates:
        key = entry["entity_id"]
        row = rows[key]
        result = _original(entry, row, run["trade_date"], source, published[key])
        if result is None:
            return missing(_NAME, run, "原分、命中路径、来源、风险或可开资格缺证")
        allowed, score = result
        if allowed:
            qualified.append((-score, key[-6:], row, [f"原终选综合分 {_fmt(score)}", *entry["paths"][:3]]))
    qualified.sort(key=lambda item: item[:2])
    return projection(_NAME, [(row, why) for _, _, row, why in qualified[:3]], member,
                      "原候选通过同日风险与可开核验后按原综合分取前三，同分按代码升序。仅供研究")
