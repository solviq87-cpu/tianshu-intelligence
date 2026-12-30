"""Shortline pool only. Index timing is a separate view, not a membership rule.

V6_BO @ 9afcee50a5de318aa48b6bfa10e152120ec534f1
server.js 459, 901–926, 5852–5908, 27785–90 and _shortline.js 58–81, 105–132, 166–181.
"""

from datetime import date

from contracts.daily_eligibility import warning_name
from contracts.observation import parse_timestamp
from .daily_patterns import _count
from .facts import _check, _scheduled_closure
from .pool_receipt import identities, market_receipt, missing, projection, sequence


SHORTLINE_FIELDS = ("previous_date", "candidates", "preselection", "previous_seals", "limit_down_count")
_NAME = "短线信号"


def _cycle(sealed, previous, down):
    if previous:
        n, base = len(previous & sealed), len(previous)
        stage = "亢奋期" if 4*n >= base else "修复期" if 10*n >= base else "冰点期"
        return stage, f"昨日封板中今日仍封板 {n}/{base}"
    if down is None:
        return None, None
    return ("冰点/退潮" if down >= 20 else "震荡/观察"), f"昨日封板实测为零，今日跌停 {down} 只"


def shortline_projection(run, packet, *, previous_day, member, scan=None):
    """Require the verified previous session and the complete final published order.

    Only if that order is proven empty may we consume a separately frozen
    same-day preselection. Recomputing one from an empty list is impossible.
    """
    if packet is None:
        return {}, {}
    source = market_receipt(run, packet, SHORTLINE_FIELDS)
    if source is None or previous_day is None:
        return missing(_NAME, run, "缺全量当日原件或相邻交易日历证明")
    p, rows, sealed = source
    _check(isinstance(previous_day, str) and previous_day == p["previous_date"]
           and date.fromisoformat(previous_day).isoformat() == previous_day
           and previous_day < run["trade_date"] and not _scheduled_closure(date.fromisoformat(previous_day)),
           "昨日封板日期与相邻交易日原件不符")
    rotation = run.get("rotation_evidence") or {}
    _check(rotation.get("previous_trade_date") in (None, previous_day), "原件与板块轮动相邻交易日冲突")
    previous = sequence(p["previous_seals"])
    prior = rotation.get("previous_streaks", {})
    earlier = None
    if scan is not None:
        _check(p["candidates"] is None and p["preselection"] is None, "复算短线不可混入已有榜单")
        if "missing" in scan:
            return missing(_NAME, run, scan["missing"])
        _check(scan["sealed"] == sealed, "短线信号与系统精选的涨停池不同")
        records = scan["published"]
        if not records and scan.get("preselection") is not None:
            earlier = scan["preselection"]
            _check(parse_timestamp(earlier["known_at"]) < parse_timestamp(packet["source_time"]),
                   "当批短线证据早于预选归档")
            records = earlier["items"]
        original = []
        for item in records:
            key = item["entity_id"]
            if key in sealed and key not in prior and (previous is None or key in previous):
                return missing(_NAME, run, "缺昨日连板高度")
            original.append(dict(entity_id=key, streak=(prior.get(key, 0) + 1 if key in sealed else 0)))
    else:
        original = sequence(p["candidates"])
    if previous is None or original is None:
        return missing(_NAME, run, "缺昨日完整封板池或原终选发布顺序")
    previous = identities(previous)
    _check(all((n > 0) == (key in previous) for key, n in prior.items()), "原件与昨日连板证据冲突")
    down = _count(p["limit_down_count"])
    _check(down is None or down + len(sealed) <= len(rows), "涨跌停家数超过全量名册")
    stage, basis = _cycle(sealed, previous, down)
    if stage is None:
        return missing(_NAME, run, "昨日无封板，缺当日跌停数量")
    fallback = sequence(p["preselection"])
    if p["preselection"] is not None and fallback is None:
        return missing(_NAME, run, "原预选归档不完整")
    names = original if original or earlier is not None else fallback
    if names is None and scan is not None and scan.get("initial_preselection"):
        return projection(_NAME, [], member, f"{basis}，{stage}。复算终选为空，已核实当日预选尚未形成", stage=stage)
    if names is None:
        return missing(_NAME, run, "已证实终选为空，缺当日原预选归档")
    _check(fallback is None or len(fallback) <= 12, "原预选超过数量上限")
    _check(all(isinstance(item, dict) and item.keys() == {"entity_id", "streak"} for item in names),
           "须提供有序证券与连板依据")
    _check(identities([i["entity_id"] for i in names]) <= rows.keys(), "候选不在同批全量行情")
    origin = "规则复算终选" if scan is not None else "终选" if original else "预选"
    if earlier is not None:
        origin = f"预选（{earlier['known_at']} 已归档，复算终选为空）"
    kept = []
    for rank, entry in enumerate(names, 1):
        key, n = entry["entity_id"], _count(entry["streak"])
        if n is None:
            return missing(_NAME, run, "原有序候选缺少当日连板证据")
        _check((n > 0) == (key in sealed) and (n >= 2) == (key in sealed and key in previous),
               "连板与相邻两日封板证据冲突")
        if key in prior and n:
            _check(n == prior[key] + 1, "原件与同批连板高度冲突")
        if stage == "亢奋期" and n >= 3:
            continue
        row = rows[key]
        if warning_name(key, row.get("name")) and row["status"] != "blocked":
            row = dict(row, status="blocked", reasons=["证券简称含风险警示或退市标记", *row["reasons"]])
        kept.append((row, [f"原{origin}第 {rank} 位，{n} 连板", basis, stage]))
    reason = f"{basis}，{stage}。仅亢奋期排除三连板及以上，按原{origin}顺序取前十"
    return projection(_NAME, kept[:10], member, reason, stage=stage)
