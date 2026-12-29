"""Corroborate the current window with independent, locally supplied records."""
from datetime import timedelta

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, STOCK, _source_id
from .pipeline import _check, _text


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


def corroborate(snapshot, permit, cutoff, current, rows, phase, source_check):
    """Never rewrite quote times or infer a clock offset from transport delay."""
    if "market_roster" not in permit and "clock_policy" not in permit and "clock_samples" not in snapshot:
        for row in rows:
            row["timely"] = False
        return dict(valid=False, state="缺少独立校时原件", offsets_ms=[]), None
    used = {_source_id(permit["master"]["source"])}
    if "upstream" in permit["master"]:
        used.add(_source_id(permit["master"]["upstream"]))
    for p in snapshot["observations"]:
        used.add(_source_id(p["source"]))
        if p["payload"]:
            used.add(_source_id(p["payload"]["upstream"]))
    if "screen" in snapshot:
        used.update((_source_id(snapshot["screen"]["source"]), _source_id(snapshot["screen"]["payload"]["upstream"])))
    roster = None
    if "market_roster" in permit:
        roster = _roster(permit, cutoff, source_check, used)
        used.update(_source_id(permit["market_roster"][k]) for k in ("source", "upstream"))
    proof, bounds = _clock(snapshot, permit, cutoff, current, phase, source_check, used)
    recent = set()
    for row in rows:
        row["timely"] = False
        if not bounds or row["price"] is None or row["kind"] not in ("trade", "matched"):
            continue
        source, end = (parse_timestamp(row[k]) for k in ("source_time", "valid_until"))
        lower, upper = bounds
        if lower < source or upper >= end:
            continue
        if upper - source <= timedelta(minutes=10):
            recent.add(row["entity_id"])
        row["timely"] = row["fresh"] and upper - source <= timedelta(seconds=15)
    if roster is None:
        return proof, None
    entities, label, end = roster
    actual = {r["entity_id"] for r in rows}
    valid = current < end and (not bounds or bounds[1] < end)
    window = valid and bounds and phase(current) in ("上午连续竞价", "下午连续竞价")
    return proof, dict(scope=label, valid=valid, total=len(entities) if valid else None,
                       absent=len(entities - actual) if valid else None,
                       outside=len(actual - entities) if valid else None,
                       received_10m=len(entities & recent) if window else None,
                       covered_10m=recent == entities == actual if window else None)
