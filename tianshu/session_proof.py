"""Corroborate the current window with independent, locally supplied records."""
from datetime import timedelta
from decimal import Decimal

from contracts.daily_eligibility import DailyFacts, RiskReview, SnapshotKey, risk_reasons

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, STOCK, _price, _source_id
from .facts import _announcements, _check, _risk, _text, _utc
from .positions import validate_reentry


def market_minutes(budget):
    """A polling cadence is not a new quote lifetime or a signal deadline."""
    minutes = 10 if budget is None else budget.get("market_minutes", 10)
    _check(type(minutes) is int and minutes in (10, 20, 30, 60), "基础轮询须选 10、20、30 或 60 分钟")
    return minutes


def _origin(record, permit, source_check, used):
    for field in ("source", "upstream"):
        value = record[field]
        source_check(value, set(permit["sources"]), permit["mode"])
        _check(_source_id(value) not in used, "独立核对不能复用被核对方的来源或上游")
    _check(_text(record["evidence_ref"]) and record["evidence_ref"] != permit["evidence_ref"],
           "缺少独立原件索引")


def _scope(record, permit):
    _check(all(record[k] == permit[k] for k in ("trade_date", "batch_id")), "独立证据跨交易日或批次")


def _roster(permit, cutoff, source_check, used):
    roster = permit["market_roster"]
    master = permit["master"]
    _check(set(roster) == {"trade_date", "batch_id", "source", "upstream", "source_time",
                           "received_time", "known_at", "valid_until", "evidence_ref", "scope",
                           "entities", "complete"} and roster["complete"] is True and "upstream" in master,
           "独立名册需要确切范围、完整性、来源和上游")
    _scope(roster, permit)
    _origin(roster, permit, source_check, used)
    issued, received, known, end = (parse_timestamp(roster[k]) for k in
                                    ("source_time", "received_time", "known_at", "valid_until"))
    _check(issued <= received <= known <= cutoff and known < end, "独立名册时点倒序或晚于本次留档")
    labels = {"SH+SZ:A": "沪深 A 股", "CN:A": "沪深京 A 股"}
    entities = roster["entities"]
    _check(roster["scope"] in labels and isinstance(entities, list) and entities
           and all(STOCK.fullmatch(e) for e in entities) and len(set(entities)) == len(entities),
           "独立名册证券重复或身份、范围不符")
    exchanges = {"SH", "SZ"} if roster["scope"] == "SH+SZ:A" else {"SH", "SZ", "BJ"}
    _check({e[:2] for e in entities} == exchanges, "名册交易所与声明范围不符")
    return set(entities), labels[roster["scope"]], end


def _duration(value):
    _check(type(value) is int and 0 <= value < 2**53, "校时容差与不确定度须有非负整数微秒依据")
    return timedelta(microseconds=value)


def _clock(snapshot, permit, cutoff, current, phase, source_check, used):
    proof = dict(valid=False, state="缺少独立校时原件", offsets_ms=[])
    if "clock_policy" not in permit:
        _check("clock_samples" not in snapshot, "校时须有经确认的来源和容差")
        return proof, None
    policy = permit["clock_policy"]
    _check(set(policy) == {"source", "upstream", "evidence_ref", "tolerance_us"}, "校时来源或容差依据不全")
    _origin(policy, permit, source_check, used)
    tolerance = _duration(policy["tolerance_us"])
    samples = snapshot.get("clock_samples", [])
    _check(isinstance(samples, list), "校时记录须为数组")
    if not samples:
        return proof, None
    previous = prior_known = None
    refs = {permit["evidence_ref"], policy["evidence_ref"]}
    for sample in samples:
        _check(set(sample) == {"trade_date", "batch_id", "source", "upstream", "local_time", "reference_time",
                               "known_at", "uncertainty_us", "valid_until", "evidence_ref"}
               and all(sample[k] == policy[k] for k in ("source", "upstream"))
               and _text(sample["evidence_ref"]) and sample["evidence_ref"] not in refs,
               "校时记录缺项、重复使用原件或非指定可信来源")
        _scope(sample, permit)
        refs.add(sample["evidence_ref"])
        local, reference, known, end = (parse_timestamp(sample[k]) for k in
                                        ("local_time", "reference_time", "known_at", "valid_until"))
        _check(local <= known <= cutoff and known < end and (previous is None or local > previous)
               and all(t.astimezone(CHINA).date().isoformat() == permit["trade_date"]
                       for t in (local, reference)), "校时记录跨日、重复、倒序或尚不可知")
        _check(prior_known is None or known >= prior_known, "校时首次知悉时间倒序")
        previous, prior_known = local, known
        error = _duration(sample["uncertainty_us"])
        offset = reference - local
        proof["offsets_ms"].append(offset / timedelta(milliseconds=1))
    # The approved uncertainty must bound the whole validity interval.
    # A previous good measurement cannot mask the latest failure.
    proof.update(measured_at=sample["local_time"], valid_until=sample["valid_until"],
                 uncertainty_us=sample["uncertainty_us"], tolerance_us=policy["tolerance_us"])
    lower, upper = current + offset - error, current + offset + error
    if permit["mode"] != "intraday":
        proof["state"] = "回放或演示仅核对原时点"
    elif current >= end:
        proof["state"] = "校时原件已过期"
    elif abs(offset) + error > tolerance:
        proof["state"] = "偏差与不确定度超过已核容差"
    elif (any(t.astimezone(CHINA).date().isoformat() != permit["trade_date"]
              or phase(t) != phase(current) for t in (lower, upper))
          or phase(cutoff) != phase(current) or upper >= parse_timestamp(permit["valid_until"])):
        proof["state"] = "校时范围跨阶段、交易日或许可期限"
    else:
        proof.update(valid=True, state="偏差在已核容差内")
        return proof, (lower, upper)
    return proof, None


def corroborate(snapshot, permit, cutoff, current, rows, phase, source_check, providers):
    """Never rewrite quote times or infer a clock offset from transport delay."""
    if "market_roster" not in permit and "clock_policy" not in permit and "clock_samples" not in snapshot:
        for row in rows:
            row["timely"] = False
        return dict(valid=False, state="缺少独立校时原件", offsets_ms=[]), None
    used = {_source_id(permit["master"]["source"])}
    if "upstream" in permit["master"]:
        used.add(_source_id(permit["master"]["upstream"]))
    used.update(map(_source_id, providers))
    if "screen" in snapshot:
        used.update((_source_id(snapshot["screen"]["source"]), _source_id(snapshot["screen"]["payload"]["upstream"])))
        risk = snapshot["screen"]["payload"].get("confirmation", {})
        if risk:
            used.update(_source_id(risk[k]) for k in ("source", "upstream"))
            for record in risk["securities"].values():
                origin = (record.get("announcements") or {}).get("source")
                if origin:
                    used.add(_source_id(origin))
    if "signal_policy" in permit:
        used.add(_source_id(permit["signal_policy"]["source"]))
    roster = None
    if "market_roster" in permit:
        roster = _roster(permit, cutoff, source_check, used)
        used.update(_source_id(permit["market_roster"][k]) for k in ("source", "upstream"))
    proof, bounds = _clock(snapshot, permit, cutoff, current, phase, source_check, used)
    recent, configured = set(), set()
    minutes = market_minutes(snapshot.get("refresh"))
    duration = timedelta(minutes=minutes)
    for row in rows:
        row["timely"] = False
        if not bounds or row["price"] is None or row["kind"] not in ("trade", "matched"):
            continue
        source, end = (parse_timestamp(row[k]) for k in ("source_time", "valid_until"))
        lower, upper = bounds
        if lower < source or upper >= end:
            continue
        if upper - source <= duration:
            configured.add(row["entity_id"])
        if upper - source <= timedelta(minutes=10):
            recent.add(row["entity_id"])
        # A current ST print belongs in the complete market tape. Its own
        # trading eligibility and focus-alert freshness remain vetoed.
        row["quote_timely"] = upper - source <= timedelta(seconds=15)
        row["timely"] = row["fresh"] and row["quote_timely"]
    if roster is None:
        return proof, None
    entities, label, end = roster
    actual = {r["entity_id"] for r in rows}
    valid = current < end and (not bounds or bounds[1] < end)
    window = valid and bounds and phase(current) in ("上午连续竞价", "下午连续竞价")
    return proof, dict(scope=label, valid=valid, total=len(entities) if valid else None,
                       absent=len(entities - actual) if valid else None,
                       outside=len(actual - entities) if valid else None,
                       market_minutes=minutes,
                       received_window=len(entities & configured) if window else None,
                       covered_window=configured == entities == actual if window else None,
                       received_10m=len(entities & recent) if window else None,
                       covered_10m=recent == entities == actual if window else None)


def validate_policy(permit, cutoff, source_check):
    """Only the local, pre-decision rules may define a trigger. No inferred thresholds."""
    rule = permit["signal_policy"]
    _scope(rule, permit)
    _check(rule.keys() - {"reentry"} == {"trade_date", "batch_id", "source", "version", "evidence_ref",
                                        "known_at", "valid_until", "levels"}
           and _text(rule["version"]) and _text(rule["evidence_ref"]), "盘中规则缺版本或原件索引")
    source_check(rule["source"], set(permit["sources"]), permit["mode"])
    known = parse_timestamp(rule["known_at"])
    _check(known <= cutoff and known < parse_timestamp(rule["valid_until"]), "盘中规则时点不符")
    if "reentry" in rule:
        validate_reentry(rule["reentry"], known)
    _check(rule["levels"] and rule["levels"].keys() <= {"opening", "momentum", "preseal"}, "盘中规则窗口不符")
    for levels in rule["levels"].values():
        _check(levels and levels.keys() <= permit["master"]["securities"].keys(), "触发条件未对应本批证券")
        for point in levels.values():
            _check(point.keys() == {"price_cny", "volume_shares", "invalid_below_cny"}
                   and _price(point["invalid_below_cny"]) < _price(point["price_cny"])
                   and type(point["volume_shares"]) is int and 0 < point["volume_shares"] < 2**53,
                   "须逐股提供原触发价、累计成交股数与下方失效价")


def screen_risks(p, permit, source_check):
    """Bind the risk observation to its scope and original time, even on an empty ranking."""
    if "confirmation" not in p:
        return {}, {}
    data = p["confirmation"]
    _scope(data, permit)
    _check(data.keys() - {"market_risk"} == {"trade_date", "batch_id", "source", "upstream", "known_at",
                                            "valid_until", "evidence_ref", "securities"}
           and _text(data["evidence_ref"]), "盘中风险原件字段或依据不符")
    sources = set(permit["sources"])
    for field in ("source", "upstream"):
        source_check(data[field], sources, permit["mode"])
    known = parse_timestamp(data["known_at"])
    _check(known.astimezone(CHINA).date().isoformat() == p["trade_date"]
           and known <= parse_timestamp(p["captured_at"]) and known < parse_timestamp(data["valid_until"]),
           "盘中风险晚于原判、跨日或有效期限不符")
    master = permit["master"]["securities"]
    _check(data["securities"].keys() <= master.keys(), "风险含批外证券")
    market = _risk(data.get("market_risk"))
    records = {}
    allowed = {"riskScore", "announcements", "sector_risk"}
    if p["kind"] == "opening":
        allowed.add("turnover_pct")
    for key, item in data["securities"].items():
        _check(item.keys() - allowed == {"entity_id", "sector", "source_time", "evidence_ref"}
               and item["entity_id"] == key and item["sector"] == master[key]["sector"]
               and _text(item["evidence_ref"]) and parse_timestamp(item["source_time"]) <= known,
               "风险未对应同股、同板块或实报时点")
        ann = item.get("announcements")
        if ann and ann.get("source") is not None:
            source_check(ann["source"], sources, permit["mode"])
        records[key] = dict(market=market, sector=_risk(item.get("sector_risk")),
                            announcement=_announcements(ann, key, known))
    # A sector-level hard risk is shared by its constituents even when
    # supplied on a security outside the final shortlist.
    denied = {data["securities"][key]["sector"]: states["sector"]
              for key, states in records.items() if states["sector"][0] == "block"}
    for key, states in records.items():
        sector = data["securities"][key]["sector"]
        if sector in denied:
            states["sector"] = denied[sector]
    return data, records


def _margin(snapshot):
    sample = snapshot["clock_samples"][-1]
    skew = (parse_timestamp(sample["reference_time"]) - parse_timestamp(sample["local_time"])
            + _duration(sample["uncertainty_us"]))
    return max(timedelta(), skew)


def scan_deadline(p, items, rows):
    """Use every required original print once. The freshest stock cannot date the full ranking."""
    bounds = [parse_timestamp(p["valid_until"])]
    sources = [parse_timestamp(p["captured_at"])]
    if p["kind"] == "momentum":
        sources.extend(parse_timestamp(s["source_time"]) for s in p["sectors"]["items"])
    for key in items:
        row = rows[key]
        if not row.get("quote_timely") or not row.get("valid_until"):
            return None
        bounds.append(parse_timestamp(row["valid_until"]))
        sources.append(parse_timestamp(row["source_time"]))
    return min(min(bounds), min(sources) + timedelta(seconds=15, microseconds=1))


def _deadline(snapshot, permit, row, rule, risk, phase_end, event, scan_end):
    """Exclusive original evidence deadline. A refresh cannot renew source time."""
    sample = snapshot["clock_samples"][-1]
    p = snapshot["screen"]["payload"]
    ends = [parse_timestamp(v["valid_until"]) for v in
            (permit, permit["market_roster"], p, rule, risk, row, sample)]
    ends.extend((phase_end, scan_end))
    if event:
        ends.append(parse_timestamp(event["valid_until"]))
        ends.append(parse_timestamp(event["source_time"]) + timedelta(seconds=15, microseconds=1))
    return min(ends)


def evidence_cap(snapshot, permit, original, row):
    ends = [parse_timestamp(original), parse_timestamp(permit["valid_until"]), parse_timestamp(row["valid_until"]),
            parse_timestamp(permit["market_roster"]["valid_until"]),
            parse_timestamp(snapshot["clock_samples"][-1]["valid_until"])]
    return min(ends) - _margin(snapshot)


def confirmation(snapshot, permit, view, row, entry, item, risk, states, hold, now, phase_end, scan_end):
    """One qualification for an original hit. No new weights or daily-candle substitution."""
    p, entity = snapshot["screen"]["payload"], row["entity_id"]
    stock = permit["master"]["securities"][entity]
    detail = risk.get("securities", {}).get(entity, {})
    stamp = parse_timestamp(entry["source_time"])
    if detail:
        _check(parse_timestamp(detail["source_time"]) == stamp, "盘中风险与成交时点不符")
    key = SnapshotKey(entity, stamp.astimezone(CHINA).date(), p["batch_id"], entry["observation_id"])
    facts = DailyFacts(key, "available", "traded" if stock["trade_status"] == "active" else "suspended",
                       stock["is_st"], stock["tradable"], item.get("turnover_pct", detail.get("turnover_pct")),
                       item["amount_cny"], "CNY", detail.get("riskScore"), row["name"])
    review = RiskReview(key, *(states[k][0] for k in ("market", "sector", "announcement"))) if states else None
    hard, missing = risk_reasons(facts, review)
    if hold == "block" or row["status"] in ("暂停", "风险拦截"):
        hard.append("已有硬风险未解除")
    elif hold:
        missing.append("原事件待核实")
    if row["reasons"]:
        missing.extend(row["reasons"])
    if not scan_end:
        missing.append("扫描所需同刻实报未全部通过逐股校时")
    if not entry["timely"] or view["mode"] != "intraday" or not view["time_proof"]["valid"]:
        missing.append("缺独立校时后的十五秒内实报")
    if not all(stock.get(k) for k in ("limit_up_cny", "limit_down_cny")):
        missing.append("缺当日上下限价依据")
    policy = permit.get("signal_policy", {})
    levels = policy.get("levels", {}).get(p["kind"], {}).get(entity)
    event = None
    if p["kind"] == "momentum":
        if p.get("stages") is not None or (p.get("candidates") is not None and
                (not isinstance(p["candidates"], dict) or "raw_scan" not in p["candidates"])):
            missing.append("归档候选只能复核，不能用于即时资格")
        event = next((e for e in reversed(row["events"]) if e["kind"] == "move" and e["active"]
                      and parse_timestamp(e["source_time"]) <= stamp
                      and parse_timestamp(e["received_time"]) <= parse_timestamp(p["captured_at"])), None)
        if not event:
            missing.append("缺同股同批有效异动原件")
    price, volume = Decimal(entry["price"]), item["volume_shares"]
    result = dict(volume_shares=volume, amount_cny=str(item["amount_cny"]), reasons=[],
                  turnover_pct=str(facts.turnover_pct) if type(facts.turnover_pct) in (int, Decimal) else None)
    if states:
        result.update(risk_score=str(facts.risk_score) if type(facts.risk_score) in (int, Decimal) else None,
                      coverage={k: v[0] for k, v in states.items()})
    miss = []
    if not levels or parse_timestamp(policy["known_at"]) > (parse_timestamp(event["source_time"]) if event else stamp):
        missing.append("缺触发前已确认的原量价条件及失效位")
    else:
        result.update(price_cny=str(levels["price_cny"]), minimum_shares=levels["volume_shares"],
                      invalid_below_cny=str(levels["invalid_below_cny"]), version=policy["version"])
        if price < levels["price_cny"]:
            miss.append("成交价未达原触发价")
        if volume < levels["volume_shares"]:
            miss.append("同日累计成交量未达原股数")
        if event:
            result.update(event_id=event["observation_id"], event_at=event["source_time"])
        if not missing and not hard:
            before_skew = _deadline(snapshot, permit, row, policy, risk, phase_end, event, scan_end)
            end = before_skew - _margin(snapshot)
            if now >= end:
                missing.append("触发证据已过期或跨阶段")
            else:
                result.update(expires_at=_utc(end), evidence_end=_utc(before_skew))
    if hard or missing or miss:
        result.update(status="blocked" if hard else "observe" if missing else "no_match",
                      reasons=list(dict.fromkeys(hard + missing + miss)))
    else:
        result.update(status="eligible", reasons=[
            f"同日成交价 {price} 元、累计 {volume} 股同时达到原条件",
            "市场、板块、个股与公告风险已核", f"低于 {levels['invalid_below_cny']} 元失效"])
    return result
