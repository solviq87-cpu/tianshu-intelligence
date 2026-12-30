"""Reconstruct the ordered input to the fourteen conditions from raw receipts.

V6_BO 9afcee50, server.js 7674–76, 7711–18, 7760–7924, 12766–12804,
13014 and analysis.js 801–852. Only the complete main-funds path is supported.
Catch-up and trend are ordered, same-run calculations supplied by the caller.
"""

from fractions import Fraction
from functools import reduce
import re

from contracts.observation import parse_timestamp
from .daily_patterns import _bars, _number, _positive
from .facts import _check, _previous, _text
from .pool_receipt import identities, market_receipt, sequence
from .wash import _rounded


def _heat(gate, data, rows, sealed):
    fields = {"threshold_pct", "known_at", "evidence_ref", "sectors"}
    _check(isinstance(gate, dict) and gate.keys() <= fields, "大单门槛或板块原件字段不符")
    if any(gate.get(k) is None for k in fields):
        return None
    threshold = _number(gate["threshold_pct"])
    _check(threshold is not None and 0 <= threshold <= 100 and _text(gate["evidence_ref"]), "大单原始门槛或凭据无效")
    close = parse_timestamp(data["trade_date"] + "T15:00:00+08:00")
    _check(close <= parse_timestamp(gate["known_at"]) <= parse_timestamp(data["known_at"]),
           "板块资金和大单门槛时点与本批不符")
    items = sequence(gate["sectors"])
    if not items:
        return None
    amounts = {}
    for item in items:
        _check(isinstance(item, dict) and item.keys() <= {"name", "main_inflow_cny"}, "须提供板块净额原件")
        name, net = item.get("name"), _number(item.get("main_inflow_cny"))
        if not _text(name) or name == "未知" or net is None:
            return None
        _check(name not in amounts, "板块净额身份重复")
        amounts[name] = float(net)
    leaders = {rows[key].get("sector") for key in sealed}
    if any(not _text(name) or name == "未知" for name in leaders):
        return None
    ranked = sorted(amounts.values(), reverse=True)
    edge = ranked[24] if len(ranked) >= 25 else ranked[-1]
    tie = len(ranked) > 25 and ranked[25] == edge
    # Avoid inventing an ordering at the 25th rank. A seal establishes
    # heat independently even for sectors tied across this boundary.
    heat = {name: net >= edge for name, net in amounts.items() if not tie or net != edge}
    heat.update(dict.fromkeys(leaders, True))
    return float(threshold), heat


def _weight(history, row, day, cutoff):
    window = history[-60:]
    bars = _bars(window, row, day, cutoff)
    if len(bars) < 25 or len(bars) != len(window):
        return None
    for prev, bar in zip(bars, bars[1:]):
        if bar["prior"] is None:
            return None
        _check(_previous(bar["trade_date"]) == prev["trade_date"] and bar["prior"] == prev["close"],
               "大单窗口价格或日历断档")
    closes = [float(b["close"]) for b in bars]
    price = closes[-1]
    # Match the source's left-to-right binary64 addition across Python versions.
    def mean(values):
        return reduce(float.__add__, values) / len(values)

    ma20 = mean(closes[-20:])
    above = price > ma20
    rising = ma20 >= mean(closes[-21:-1]) * .998
    below60 = len(closes) >= 60 and price <= mean(closes)
    high = max(float(b["high"]) for b in bars)
    drop = _rounded((high-price)/high*100, 1)
    gain = _rounded((price-closes[-21])/closes[-21]*100, 1)
    if not above and not rising:
        weight = .4 if drop > 28 else .25
    elif above and rising:
        weight = .8 if below60 else 1 if drop <= 12 else .85
    else:
        weight = .6
    if drop <= 6 and gain >= 15:
        weight *= .85
    if below60:
        weight *= .70
    return _rounded(weight, 3)


def _flows(inputs, rows, threshold):
    fields = {"entity_id", "float_cap_cny", "main_pct", "main_inflow_cny", "listed_on", "funds"}
    _check(all(isinstance(i, dict) and i.keys() <= fields for i in inputs), "须提供全量原始资金字段")
    keys = identities([i.get("entity_id") for i in inputs])
    _check(keys <= rows.keys() and len({k[-6:] for k in keys}) == len(keys), "大单名册同批身份不符")
    if keys != rows.keys():
        return None
    caps, base = {}, []
    for item in inputs:
        key = item["entity_id"]
        row = rows[key]
        cap = _positive(item.get("float_cap_cny"))
        pct, net = _number(item.get("main_pct")), _number(item.get("main_inflow_cny"))
        price, prior, amount = (_positive(row.get(k)) for k in ("price", "prior", "amount"))
        if None in (cap, pct, net, price, prior, amount) or not _text(row.get("name")):
            return None
        _check(abs(pct) <= 100 and abs(pct-net*100/amount) <= Fraction(1, 200),
               "大单主力净额与占比不符")
        _check(_positive((row.get("bar") or {}).get("float_cap_cny")) in (None, cap),
               "大单市值与日线不符")
        if cap < 4_000_000_000 or re.search(r"^(?:S|\*ST)|退", row["name"], re.I):
            continue
        caps[key] = _rounded(float(cap)/1e8, 1)
        if (not key[-6:].startswith(("30", "68")) and 0 < 100*(price/prior-1) < 8
                and float(pct) > threshold and net > 0):
            base.append((float(pct), float(net), key))
    return caps, sorted(base, key=lambda r: r[:2], reverse=True)[:20]


def scope(run, packet, histories, catchup, trend):
    """Return up to 120 identities, or None when the union is not established."""
    if packet is None or catchup is None or trend is None or "raw_scan" not in (packet.get("payload") or {}):
        return None
    receipt = market_receipt(run, packet, ("raw_scan",))
    if receipt is None:
        return None
    data, rows, sealed = receipt
    if (run.get("breadth") or {}).get("qualified_observed", len(rows)) != len(rows):
        return None
    for group in (catchup, trend):
        _check(isinstance(group, list) and identities(group) <= rows.keys(), "补涨或趋势身份与本批不符")
    raw = data["raw_scan"]
    if raw is None:
        return None
    _check(isinstance(raw, dict) and raw.keys() <= {"universe", "flow_gate", "model_state", "preselection_state"},
           "原始扫描字段不符")
    inputs = sequence(raw.get("universe"))
    if inputs is None or raw.get("flow_gate") is None:
        return None
    context = _heat(raw["flow_gate"], data, rows, sealed)
    if context is None:
        return None
    threshold, heat = context
    flows = _flows(inputs, rows, threshold)
    if flows is None:
        return None
    caps, base = flows
    cutoff = parse_timestamp(run["as_of"])
    ranked = []
    for pct, net, key in base:
        hot = heat.get(rows[key].get("sector"))
        history = (histories or {}).get(key)
        if hot is None or not history:
            return None
        weight = _weight(history, rows[key], run["trade_date"], cutoff)
        if weight is None:
            return None
        pct = _rounded(pct, 1)
        score = _rounded(pct * weight * (1.15 if hot else .85), 2)
        ranked.append((score, pct, _rounded(net, 0), key))
    ranked.sort(key=lambda r: r[:3], reverse=True)
    light = [r for r in ranked if caps[r[-1]] < 500][:8]
    heavy = [r for r in ranked if caps[r[-1]] >= 500][:4]
    big = [r[-1] for r in sorted(light + heavy, key=lambda r: r[:2], reverse=True)]
    combined = data["current_seals"]["items"] + catchup + big + trend
    return list(dict.fromkeys(key for key in combined if key in caps))[:120]
