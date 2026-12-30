"""One daily run, from a frozen data export to auditable decisions."""

from collections import Counter
from datetime import datetime, time
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from hashlib import sha256
import json
import re
import unicodedata

from contracts.daily_eligibility import RISK_REASONS, DailyFacts, RiskReview, SnapshotKey, assess_daily, valid_score
from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import CHINA, daily_measures, normalized_id, verify_daily
from .strategy import evaluate, observed_breadth
from .market import context_evidence, daily_bar
from .charts import validate_minutes
from .chart_evidence import validate_chart_evidence
from .rotation import ROTATION_FIELDS, rotation_evidence

VERSION = "1.0.0"
_POOL_PACKETS = ("frontier", "shortline", "preseal", "catchup", "system_picks", "reserve", "auction",
                 "momentum", "wash_pool", "relay")
_LOW_COVERAGE = "全市场合格覆盖不足 80%，无法核实市场宽度"

_RISK_MARKERS = {
    "停牌", "不可交易", "风险警示证券", "触发硬风险", "存在已确认的公告风险",
    "证券简称含风险警示或退市标记", "风险警示状态未知", "交易资格未知",
    "成交额不足500万元", "个股风险分达到85", "个股风险分缺失或无效",
    "风险证据缺失或快照不符", normalized_id(_LOW_COVERAGE),
} | {reason for states in RISK_REASONS.values() for reason in states.values()}

# Published mainland A-share closures (month, first day, last day), inclusive.
# These can disprove an opening claim, never establish one. See README for notices.
_CLOSURES = {
    2026: ((1, 1, 3), (2, 15, 23), (4, 4, 6), (5, 1, 5),
           (6, 19, 21), (9, 25, 27), (10, 1, 7)),
    2027: ((1, 1, 3), (2, 5, 13), (4, 3, 5), (5, 1, 5),
           (6, 9, 9), (9, 15, 15), (10, 1, 7)),
}


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _scheduled_closure(day):
    return day.weekday() >= 5 or any(
        m == day.month and first <= day.day <= last
        for m, first, last in _CLOSURES.get(day.year, ())
    )


def _text(value, *, allow_risk_marker=False):
    # A populated field can still be an explicit marker for missing evidence.
    try:
        key = normalized_id(value)
        if allow_risk_marker:
            return True
        # The workbench joins verdicts with a semicolon, folded to ASCII by NFKC.
        # Compare whole markers only. Never infer a hard block from prose.
        parts = [part for part in key.split(";") if part]
        return bool(parts) and all(normalized_id(part) not in _RISK_MARKERS for part in parts)
    except ValueError:
        return False


def _proof(data, day, batch, cutoff):
    _check(isinstance(data, dict) and data.get("trade_date") == day
           and data.get("batch_id") == batch, "证据日期或批次与日线不一致")
    _check(_text(data.get("source")), "缺少证据来源")
    known = parse_timestamp(data.get("known_at"))
    _check(known <= cutoff and known.astimezone(CHINA).date().isoformat() == day,
           "证据时间不在当日可知范围内")
    return known


def _risk(record):
    if not isinstance(record, dict):
        return "unknown", "缺少风险依据"
    _check(record.keys() <= {"covered", "blocked", "reason"}, "风险证据含未核验字段")
    reason = record.get("reason")
    if record.get("blocked") is True:
        return "block", reason if _text(reason, allow_risk_marker=True) else "触发硬风险"
    if record.get("covered") is True and record.get("blocked") is False and _text(reason):
        return "clear", reason
    return "unknown", "覆盖或审核依据不足"


def _announcements(record, entity, cutoff):
    if record is None:
        return "unknown", "公告覆盖未知"
    _check(isinstance(record, dict) and record.keys() <= {"covered", "source", "items"},
           "公告汇总格式有误或含未核验字段")
    if "items" not in record:
        return "unknown", "公告覆盖未知"
    _check(isinstance(record["items"], list), "公告明细必须为数组")
    complete = record.get("covered") is True and _text(record.get("source"))
    titles, blocked_titles = [], []
    for item in record["items"]:
        _check(isinstance(item, dict) and item.get("entity_id") == entity,
               "公告与证券身份不符")
        _check(item.keys() <= {"entity_id", "title", "published_at", "known_at", "blocked"},
               "公告记录含未核验字段")
        published = parse_timestamp(item.get("published_at"))
        known = parse_timestamp(item.get("known_at"))
        _check(published <= known <= cutoff, "公告发布时间或首次获知时间不符")
        hard = item.get("blocked") is True
        has_title = _text(item.get("title"), allow_risk_marker=hard)
        complete &= has_title and type(item.get("blocked")) is bool
        if hard:
            blocked_titles.append(item["title"] if has_title else "存在已确认的公告风险")
        if has_title:
            titles.append(item["title"])
    if blocked_titles:
        return "block", "；".join(blocked_titles)
    if not complete:
        return "unknown", "公告覆盖或研判不完整"
    return "clear", "；".join(titles) or "已核对覆盖范围，无相关公告"


def _check_session(data, ref, permit, day, cutoff):
    """All external evidence must have been knowable at the original decision."""
    calendar, master = permit.get("calendar"), permit.get("master")
    for record, source in ((calendar, data["calendar_source"]), (master, data["master_source"])):
        _check(isinstance(record, dict) and record.get("source") == source
               and record.get("trade_date") == day
               and parse_timestamp(record.get("known_at")) <= cutoff,
               "日历或名册来源、日期、可知时刻不符")
    shared = {"source", "trade_date", "known_at"}
    benchmark = ref["benchmark"]
    known = parse_timestamp(benchmark["known_at"])
    _check(known <= cutoff and ("decision_at" in data or parse_timestamp(benchmark["received_time"]) <= known),
           "核价证据晚于原判定或当日尚未接收")
    _check(calendar.keys() == shared | {"is_open", "session_close"}
           and master.keys() == shared | {"securities"}, "日历或名册含未核验字段")
    _check(calendar.get("is_open") is True
           and parse_timestamp(calendar.get("session_close")) == parse_timestamp(ref["session_close"]),
           "独立日历不支持该交易日或收盘时刻")
    securities = master.get("securities")
    _check(isinstance(securities, dict) and securities.keys() == ref["closes"].keys(),
           "当日证券名册没有覆盖同一核对范围")
    for record in data["evidence"]:
        stock = securities[record["entity_id"]]
        _check(isinstance(stock, dict)
               and stock.keys() == {"name", "sector", "trade_status", "is_st", "tradable"}
               and stock.get("trade_status") == "traded"
               and stock.get("name") == record.get("name") and stock.get("sector") == record.get("sector")
               and all(type(stock.get(k)) is bool and stock[k] is record.get(k)
                       for k in ("tradable", "is_st")), "证券身份、板块或交易状态与独立名册不符")


def _simulated_source(name):
    """Reject explicit data labels. A product name alone cannot establish provenance."""
    key = normalized_id(name)
    # Exported column labels often join words with underscores or spaces.
    compact = re.sub(r"[\W_]+", "", key)
    if "synthetic" in compact or "合成" in compact:
        return True
    if re.search(r"(模拟|仿真|演示|示例|测试)(数据|行情|报价|日线|样本|来源|市场|快照|名册|公告|因子|基准|源)", compact):
        return True
    label = unicodedata.normalize("NFKC", name).casefold().replace("_", " ")
    marker = r"(?<![a-z0-9])(?:simulated|simulation|mock|demo|fixture|test)(?:quotes?|feed|data|market)?(?![a-z0-9])"
    return bool(re.search(marker, label) or re.search(marker, key) or re.fullmatch(marker, compact)
                or re.search(r"(?<!\w)(?:模拟|仿真|演示|示例|测试)(?!\w)", label))


def _packet_sources(packet):
    validate_observation(packet)
    _check(packet["quality"] == "available", "补充行情不可用")
    return packet["source"], packet["payload"]["upstream"]


def _authorize(data, reference, permit, day, now, cutoff):
    mode = data["mode"]
    _check(mode in ("synthetic", "historical", "daily"), "输入用途无效")
    sources = {data["calendar_source"], data["master_source"], reference["source"]}
    for field in ("breadth", "context", "next_session", "rotation", *_POOL_PACKETS):
        if field in data["market"]:
            sources.update(_packet_sources(data["market"][field]))
    for stock in data["evidence"]:
        for field in ("bar", "minutes", "pattern_inputs", "relay_review", "book", "adjustment", "wash"):
            if field in stock:
                sources.update(_packet_sources(stock[field]))
        _check(isinstance(stock.get("research", []), list), "研究证据必须按分项提供")
        for packet in stock.get("research", []):
            sources.update(_packet_sources(packet))
        extra = stock.get("measurements", {})
        _check(isinstance(extra, dict) and extra.keys() <= {"turnover_pct", "volume_ratio"},
               "补充行情仅接受换手率和量比")
        for packet in extra.values():
            sources.update(_packet_sources(packet))
    for record in [data["market"], *data["evidence"]]:
        sources.add(record.get("source"))
        announcements = record.get("announcements")
        if isinstance(announcements, dict):
            if announcements.get("items"):
                _check(_text(announcements.get("source")), "含公告明细时必须提供获准来源")
            if announcements.get("source"):
                sources.add(announcements["source"])
    _check(all(map(_text, sources)), "缺少数据、日历或证券名册来源")
    if mode == "synthetic":
        _check(reference["source"] == "synthetic", "合成输入须使用合成来源")
        return
    sources.update((reference["quote_origin"]["upstream"], reference["benchmark"]["source"],
                    reference["benchmark"]["upstream"]))
    _check(not any(map(_simulated_source, sources)), "禁止将合成或模拟输入改标为真实或历史数据")
    # The operator must verify the underlying agreement outside the program.
    _check(isinstance(permit, dict) and normalized_id(permit.get("evidence_ref"))
           and permit.get("mode") == mode and permit.get("trade_date") == day
           and permit.get("batch_id") == reference["batch_id"]
           and isinstance(permit.get("sources"), list) and sources <= set(permit["sources"])
           and permit.get("local_analysis_and_archive") is True
           and parse_timestamp(permit.get("valid_until")) > now,
           "未提供匹配本批次、用途和全部来源的有效本地分析与留档授权记录")
    _check(set(permit) == {"mode", "trade_date", "batch_id", "sources", "evidence_ref",
                           "local_analysis_and_archive", "valid_until", "calendar", "master"},
           "本地核对材料缺失或含未核验字段")
    _check_session(data, reference, permit, day, cutoff)


def _bound_payload(packet, owner, entity, fields, close, verified, known, replay):
    payload = packet["payload"]
    _check(payload.keys() == {"entity_id", "trade_date", "batch_id", "upstream",
                              "evidence_ref", "known_at", *fields}
           and packet["entity_id"] == payload["entity_id"] == entity
           and payload["trade_date"] == owner["trade_date"] and payload["batch_id"] == owner["batch_id"]
           and _text(payload["evidence_ref"]), "补充行情的身份、日期、批次或凭据不符")
    _check(all(not set("/?#@").intersection(normalized_id(name))
               for name in (packet["source"], payload["upstream"])),
           "补充行情须用不含请求地址的来源名和上游名")
    source = parse_timestamp(packet["source_time"])
    receipt = parse_timestamp(packet["received_time"])
    available = parse_timestamp(payload["known_at"])
    _check(close <= source <= available <= known and receipt <= verified
           and (replay or receipt <= available), "补充行情时点不符")
    return payload


def _market_breadth(market, scores, quotes, close, verified, known, replay):
    packet = market["breadth"]
    fields = ("universe_size", "qualified_observed", "qualified_up", "qualified_down", "qualified_flat")
    payload = _bound_payload(packet, market, "CN:market:A", fields, close, verified, known, replay)
    counts = {key: payload[key] for key in fields}
    score = observed_breadth(**counts)
    # Overlap can disprove a claimed partition, never supply its denominator.
    directions = {"qualified_up": 0, "qualified_down": 0, "qualified_flat": 0}
    for observation, _ in quotes.values():
        quote = observation["payload"]
        price, prior = quote["close_cny_unadjusted"], quote["reference_close_cny"]
        key = "qualified_up" if price > prior else "qualified_down" if price < prior else "qualified_flat"
        directions[key] += 1
    unobserved = counts["universe_size"] - counts["qualified_observed"]
    _check(sum(max(0, n - counts[k]) for k, n in directions.items()) <= unobserved,
           "市场覆盖与本批收盘涨跌方向冲突")
    if score is not None and "breadthScore" in scores:
        direct = scores["breadthScore"]
        _check(valid_score(direct) and score == direct, "市场宽度分与合格覆盖复算结果冲突")
    evidence = dict(counts, source=packet["source"], source_time=packet["source_time"],
                    received_time=packet["received_time"], known_at=payload["known_at"],
                    score=str(score) if score is not None else None)
    # A direct score cannot override an explicitly insufficient denominator.
    return scores | {"breadthScore": score}, evidence


def _bar(ev, price, amount, native, close, verified, known, replay):
    packet = ev["bar"]
    fields = {"open", "high", "low", "close", "volume", "currency", "price_basis", "volume_unit"}
    options = {"upper_limit", "lower_limit", "float_cap_cny", "total_cap_cny", "limit_pct"}
    fields.update(options.intersection(packet["payload"]))
    payload = _bound_payload(packet, ev, ev["entity_id"], fields, close, verified, known, replay)
    return daily_bar(payload, price, amount, native) | {
        k: packet[k] for k in ("source", "source_time", "received_time")}


def _measurements(ev, turnover, close, verified, known, replay):
    """Bind each supplemental reading before it can enter the existing rules."""
    values = {"turnover_pct": turnover, "volume_ratio": ev.get("volume_ratio")}
    evidence = {}
    for field, packet in ev.get("measurements", {}).items():
        payload = _bound_payload(packet, ev, ev["entity_id"], (field,), close, verified, known, replay)
        value = payload[field]
        # A zero can be a provider's no-data sentinel on a traded day.
        _check(type(value) in (int, Decimal), "补充行情数值格式有误")
        number = Decimal(value)
        _check(number.is_finite() and number > 0
               and abs(number.as_tuple().exponent) <= 256 and number.adjusted() <= 256,
               "补充行情须为口径明确的正数，零占位不可补缺")
        previous = values[field]
        _check(previous is None or (type(previous) in (int, Decimal) and previous == value),
               "补充行情与原始换手率或量比冲突")
        values[field] = value
        evidence[field] = {"source": packet["source"], "source_time": packet["source_time"],
                           "received_time": packet["received_time"], "value": str(value)}
    return values["turnover_pct"], values["volume_ratio"], evidence


def _canonical(value):
    """Deterministic JSON retaining decimal numbers as numbers, not strings."""
    if isinstance(value, Decimal):
        _check(value.is_finite(), "数值必须有限")
        return str(value)
    if isinstance(value, list):
        return "[" + ",".join(map(_canonical, value)) + "]"
    if isinstance(value, dict):
        return "{" + ",".join(_canonical(k) + ":" + _canonical(value[k])
                              for k in sorted(value)) + "}"
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _fingerprint(obj):
    return sha256(_canonical(obj).encode()).hexdigest()


def snapshotter(market):
    """Retain the canonical bytes of [observation, evidence, market] in every reader."""
    market_suffix = ("," + _canonical(market) + "]").encode()

    def snapshot(original, evidence):
        digest = sha256(("[" + _canonical(original) + "," + _canonical(evidence)).encode())
        digest.update(market_suffix)
        return digest.hexdigest()

    return snapshot


def _run(data, ref, now, permit):
    _check(now.utcoffset() is not None, "当前时刻缺少时区")
    _check(data.keys() <= {"observations", "mode", "decision_at", "expires_at", "calendar_source",
                           "master_source", "evidence", "market"}, "快照含未核验字段")
    quotes = verify_daily(ref, data["observations"], require_independent=data.get("mode") != "synthetic")
    verified = parse_timestamp(ref["as_of"])
    _check("decision_at" not in data or data["mode"] == "historical",
           "仅历史回放可另列原判定时刻")
    decision_at = data.get("decision_at", ref["as_of"])
    cutoff = parse_timestamp(decision_at)
    close_time = parse_timestamp(ref["session_close"])
    expires = parse_timestamp(data["expires_at"])
    session = close_time.astimezone(CHINA)
    day = session.date()
    _check(not _scheduled_closure(day), "周末或公告休市日，请核对交易日历")
    _check(session.time() == time(15), "仅支持沪深北普通交易日北京时间15点收盘的股票日线")
    batch = ref["batch_id"]
    _check(close_time <= cutoff <= verified <= now and cutoff < expires
           and cutoff.astimezone(CHINA).date() == day,
           "原判定须在交易日收盘后且处于有效窗口内，跨日核验须提供当时判定时刻")
    if data["mode"] == "daily":
        _check(day == now.astimezone(CHINA).date() and now < expires,
               "非当日日线或已过期，请按获准历史用途复核")
    records = data["evidence"]
    _check(isinstance(records, list) and all(isinstance(e, dict) for e in records)
           and isinstance(data["market"], dict), "缺少证券或市场证据")
    by_key = {e["entity_id"]: e for e in records}
    _check(len(records) == len(by_key) and by_key.keys() == ref["closes"].keys(),
           "证券证据重复、缺失或超出核对范围")
    _authorize(data, ref, permit, day.isoformat(), now, cutoff)
    market = data["market"]
    _check(market.keys() <= {"trade_date", "batch_id", "known_at", "source", "scores", "risk",
                             "breadth", "context", "next_session", "rotation", *_POOL_PACKETS},
           "市场证据含未核验字段")
    market_time = _proof(market, day.isoformat(), batch, cutoff)
    _check(market_time >= close_time, "未收盘的市场统计不能用于收盘判定")
    market_state, market_reason = _risk(market.get("risk"))
    market_scores = market.get("scores", {})
    _check(isinstance(market_scores, dict), "市场分项格式有误")
    breadth = None
    context = None
    next_session = None
    if any(key in market for key in _POOL_PACKETS):
        from .pool_archive import validate_market_packets
        validate_market_packets(market, close_time, verified, market_time, "decision_at" in data)
    if "next_session" in market:
        from .review import project_next_session
        packet = market["next_session"]
        _bound_payload(packet, market, "CN:market:A", ("calendar", "securities"),
                       close_time, verified, market_time, "decision_at" in data)
        next_session = project_next_session(packet, by_key)
    if "context" in market:
        packet = market["context"]
        payload = _bound_payload(packet, market, "CN:market:A", ("indexes", "membership_at", "sector_sizes"),
                                 close_time, verified, market_time, "decision_at" in data)
        context = context_evidence(payload, Counter(e["sector"] for e in records), close_time)
        context.update({k: packet[k] for k in ("source", "source_time", "received_time")})
        context["known_at"] = payload["known_at"]
    if "breadth" in market:
        market_scores, breadth = _market_breadth(
            market, market_scores, quotes, close_time, verified, market_time, "decision_at" in data)
        if breadth["score"] is None and market_state == "clear":
            market_state, market_reason = "unknown", _LOW_COVERAGE
    # Delivery order is not part of the identity of a batch.
    data = data | {field: sorted(data[field], key=lambda r: r["entity_id"])
                   for field in ("observations", "evidence")}
    rows = []
    snapshot = snapshotter(market)
    for original in data["observations"]:
        entity = original["entity_id"]
        obs, native = quotes[entity]
        ev = by_key[entity]
        _check(ev.keys() <= {"entity_id", "trade_date", "batch_id", "known_at", "source",
                             "name", "sector", "turnover_pct", "turnover_bp", "volume_ratio",
                             "amount", "amount_unit", "amount_parts", "measurements", "bar", "minutes",
                             "is_st", "tradable", "factors", "sector_risk", "announcements",
                             "pattern_inputs", "research", "relay_review", "book", "adjustment", "wash"},
               "个股证据含未核验字段")
        known = _proof(ev, day.isoformat(), batch, cutoff)
        received = parse_timestamp(obs["received_time"])
        # A later download of a historical quote cannot change the original
        # information set. Current decisions still require actual receipt.
        if "decision_at" in data:
            _check(known >= parse_timestamp(obs["source_time"]), "历史因子早于行情源时刻")
        else:
            _check(known >= received, "当日因子早于本次行情接收")
        _check(_text(ev.get("name")) and _text(ev.get("sector")), "缺少证券名称或板块")
        quote = obs["payload"]
        price, prior = quote["close_cny_unadjusted"], quote["reference_close_cny"]
        pct = (Fraction(price) - Fraction(prior)) * 100 / Fraction(prior)
        factors = ev.get("factors", {})
        _check(isinstance(factors, dict), "因子格式有误")
        key = SnapshotKey(entity, day, batch, snapshot(original, ev))
        amount, turnover = daily_measures(ev, native)
        turnover, ratio, measurements = _measurements(
            ev, turnover, close_time, verified, known, "decision_at" in data)
        facts = DailyFacts(key, obs["quality"], quote["trade_status"], ev.get("is_st"),
                           ev.get("tradable"), turnover, amount,
                           "CNY" if native else ev.get("amount_unit"), factors.get("riskScore"),
                           name=ev["name"])
        chart = {}
        bar = native.get("bar", {})
        valid_amount = amount if facts.amount_unit == "CNY" and type(amount) in (int, Decimal) else None
        if "bar" in ev:
            bar = _bar(ev, price, valid_amount, bar, close_time, verified, known, "decision_at" in data)
            chart["bar"] = bar
        # Both native and supplemental limits must bracket the day's exchange
        # reference, even when no percentage rule accompanies the bar.
        _check(("upper_limit" not in bar or Decimal(bar["upper_limit"]) >= prior)
               and ("lower_limit" not in bar or Decimal(bar["lower_limit"]) <= prior),
               "日线限价与当日适用前收冲突")
        chart.update(validate_chart_evidence(ev, close_time, verified, known, "decision_at" in data,
                                             prior=prior, bar=bar))
        if any(k in ev for k in ("pattern_inputs", "research", "relay_review", "wash")):
            from .pool_archive import validate_inputs
            validate_inputs(ev, close_time, verified, known, "decision_at" in data)
        if "minutes" in ev:
            chart["minutes"] = validate_minutes(ev["minutes"], ev, verified, known, "decision_at" in data,
                                                price=price, amount=valid_amount, bar=bar or None)
        sector, sector_reason = _risk(ev.get("sector_risk"))
        announcements, ann_reason = _announcements(ev.get("announcements"), entity, known)
        review = RiskReview(key, market_state, sector, announcements)
        gaps = []
        ensemble, rules = evaluate(key, pct, turnover, factors, market_scores,
                                   amount_cny=amount if facts.amount_unit == "CNY" else None,
                                   volume_ratio=ratio, gaps=gaps)
        result = assess_daily(facts, review, ensemble)
        reasons = list(result.reasons)
        if ensemble is None:
            reasons = [r for r in reasons if r != "组合证据缺失或快照不符"]
            reasons.extend(gaps)
            reasons.append("无法判定组合" if gaps else "必要因子、换手率或市场分项不完整，无法判定组合")
        rows.append({
            "entity_id": entity, "name": ev["name"], "sector": ev["sector"],
            "signal_id": _fingerprint([data["mode"], entity, day.isoformat(), "close"]),
            "snapshot_id": key.snapshot_id, "source_time": obs["source_time"],
            "received_time": obs["received_time"], "status": result.status,
            **chart,
            **({"measurements": measurements} if measurements else {}),
            "reasons": reasons, "rules": rules, "price": str(price), "prior": str(prior),
            "pct": f"{Decimal(pct.numerator) / pct.denominator:+.2f}",
            "amount": str(facts.amount) if facts.amount_unit == "CNY"
            and type(facts.amount) in (int, Decimal) and facts.amount >= 0 else None,
            "turnover": str(turnover) if type(turnover) in (int, Decimal) and turnover >= 0 else None,
            "risk": [["市场", market_state, market_reason], ["板块", sector, sector_reason],
                     ["公告", announcements, ann_reason]],
        })
    run = {
        "trade_date": day.isoformat(), "batch_id": batch, "source": ref["source"],
        "mode": data["mode"], "as_of": decision_at, "expires_at": data["expires_at"],
        **({"breadth": breadth} if breadth else {}),
        **({"context": context} if context else {}),
        **({"next_session": next_session} if next_session else {}),
        **({"verified_at": ref["as_of"]} if "decision_at" in data else {}),
        **({"benchmark_source": ref["benchmark"]["source"],
            "benchmark_time": ref["benchmark"]["source_time"]} if data["mode"] != "synthetic" else {}),
        "version": VERSION, "rows": rows,
        # Retain the actual point-in-time evidence locally, never return it over HTTP.
        "frozen_inputs": _canonical([ref, data]),
        "authorization_ref": permit["evidence_ref"] if data["mode"] != "synthetic" else None,
        "session_evidence": _canonical([permit["calendar"], permit["master"]])
        if data["mode"] != "synthetic" else None,
    }
    if data["mode"] == "daily":
        # Preserve the original decision window in frozen_inputs. Every live
        # consumer shares the shorter business / permission deadline.
        run["authorization_until"] = permit["valid_until"]
        if parse_timestamp(permit["valid_until"]) < expires:
            run["expires_at"] = permit["valid_until"]
    if "rotation" in market:
        packet = market["rotation"]
        payload = _bound_payload(packet, market, "CN:market:A", ROTATION_FIELDS, close_time,
                                 verified, market_time, "decision_at" in data)
        run["rotation_evidence"] = rotation_evidence(payload, run) | {
            k: packet[k] for k in ("source", "source_time", "received_time")}
    return run


def analyze(data: dict, reference: dict, now: datetime, permit=None) -> dict:
    """Reject an invalid batch before opening the archive transaction."""
    try:
        with localcontext(Context(prec=34)):
            return _run(data, reference, now, permit)
    except (KeyError, TypeError, ArithmeticError, AttributeError, RecursionError) as exc:
        raise ValueError("输入字段、单位或数值格式不正确，整批未写入") from exc
