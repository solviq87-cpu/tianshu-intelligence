"""Sector catch-up research score. It is not a calibrated probability.

V6_BO @ 9afcee50a5de318aa48b6bfa10e152120ec534f1
server.js 20203–13, 20351–58, 21179–98, 21506–21609 and analysis.js 82.
"""

from collections import defaultdict
from fractions import Fraction
import re

from .daily_patterns import _count, _number, _positive
from .market import _change
from .facts import _check
from .pool_receipt import identities, market_receipt, missing, projection, sequence, sector_roles


CATCHUP_FIELDS = ("sectors",)
_NAME = "补涨链"


def _components(group, fields, expected):
    items = sequence(group)
    if items is None:
        return None
    _check(all(isinstance(i, dict) and i.keys() == fields for i in items), "板块明细证明不符")
    supplied = identities([i["entity_id"] for i in items])
    _check(supplied <= expected, "证券与原板块映射冲突")
    return items if supplied == expected else None


def _sectors(groups, rows, sealed, prior):
    """Only one-to-one, fully reconciled sector mappings are supported."""
    roster = defaultdict(set)
    for key, row in rows.items():
        roster[row["sector"]].add(key)
    required = {rows[k]["sector"] for k in sealed}
    found, ranked = set(), []
    for group in groups:
        _check(isinstance(group, dict) and group.keys() == {"name", "main_inflow_cny", "seals", "members"},
               "板块原件字段不符")
        name = group["name"]
        _check(isinstance(name, str) and name in required and name not in found and name != "未知",
               "封板主线缺失、重复或与本批不符")
        found.add(name)
        upper = _components(group["seals"], {"entity_id", "streak"}, roster[name] & sealed)
        members = _components(group["members"], {"entity_id", "main_inflow_cny", "main_pct", "float_cap_cny"},
                              roster[name])
        flow = _number(group["main_inflow_cny"])
        if upper is None or members is None or flow is None:
            return None
        leaders = []
        for item in upper:
            key, height = item["entity_id"], _count(item["streak"])
            amount = _positive(rows[key].get("amount"))
            if height is None or amount is None:
                return None
            _check(height > 0, "封板证券须有正连板数")
            _check(key not in prior or height == prior[key] + 1, "连板高度与昨日证据冲突")
            leaders.append((key, name, height, amount))
        roles = sector_roles(leaders)
        height = max(v[1] for v in roles.values())
        leader = next((key for key, role in roles.items() if role[0] == "龙头"), None)
        ranked.append((10 * len(upper) + 20 * height, leader, height, len(upper), flow, members))
    if found != required:
        return None
    return sorted(ranked, key=lambda item: item[0], reverse=True)[:8]


def _within_sector(rows, members, sealed):
    ranked = []
    for item in members:
        key = item["entity_id"]
        row = rows[key]
        if key in sealed or re.search(r"^S|^\*ST|退", row["name"], re.I):
            continue
        pct = _change(row["price"], row["prior"]) * 100
        if not -1 <= pct <= 9:
            continue
        net = _number(item["main_inflow_cny"])
        amount = _positive(row.get("amount"))
        main = _number(item["main_pct"])
        cap = _positive(item["float_cap_cny"])
        if None in (net, amount, main, cap):
            return None
        _check(abs(net) <= amount and abs(main) <= 100 and main * net >= 0, "主力金额、占比或方向冲突")
        reported = _positive((row.get("bar") or {}).get("float_cap_cny"))
        _check(reported is None or reported == cap, "流通市值与同批日线冲突")
        ranked.append((net + amount / 50, row, pct, main, cap))
    return sorted(ranked, key=lambda item: item[0], reverse=True)[:10]


def catchup_projection(run, packet, *, member):
    """Use the confirmed sector height. No bonus depends on the leader identity."""
    if packet is None:
        return {}, {}
    receipt = market_receipt(run, packet, CATCHUP_FIELDS)
    if receipt is None or (groups := sequence(receipt[0]["sectors"])) is None:
        return missing(_NAME, run, "缺当日全量封板板块与同批行情")
    _, rows, sealed = receipt
    prior = (run.get("rotation_evidence") or {}).get("previous_streaks", {})
    boards = _sectors(groups, rows, sealed, prior)
    if boards is None:
        return missing(_NAME, run, "缺完整板块映射、连板、成交额或净流入原件")
    scores = []
    for _, leader, height, count, flow, members in boards:
        selected = _within_sector(rows, members, sealed)
        if selected is None:
            return missing(_NAME, run, "候选的同批主力、成交额或流通市值缺证")
        base = 35 + min(18, (height - 1) * 6) + min(16, count * 4) + (5 if flow > 0 else 0)
        for _, row, pct, main, cap in selected:
            raw = base + (8 if 2 <= pct <= 6 else 4) + min(12, main * 3 / 2)
            score = max(30, min(92, int(raw + Fraction(1, 2))))
            if cap < 3_500_000_000 and height < 2 and score < 80:
                continue
            basis = (f"龙头 {rows[leader]['name']}（{leader.replace(':stock:', ' ')}）为 {height} 板"
                     if leader else f"最高 {height} 板，同高同额，龙头待核")
            why = [f"{row['sector']}封板 {count} 只，{basis}", f"原规则分 {score}，非概率"]
            scores.append((score, row, why))
    scores.sort(key=lambda v: v[0], reverse=True)
    return projection(_NAME, [(row, why) for _, row, why in scores[:12]], member,
                      "按封板数与高度取前八板块，各取资金与成交额排序前十，过市值门后按原规则分取前十二",
                      source_order=[row["entity_id"] for _, row, _ in scores[:12]])
