"""Closing relay research, reusing the common observations, sector roles and model.

Independent mathematics checked at V6_BO 9afcee50a5de318aa48b6bfa10e152120ec534f1
analysis.js 82, 966–1048, 1108–1205; server.js 1959, 2227–2287, 2569–77,
2634–66, 3179–3231, 6224–51, 20277–20310, 20333–63, 20609–20741, 20817–20943;
src/core/probability-contract.js 5–28. No cached cards, orders or notifications.
"""

from collections import defaultdict
from datetime import date
from math import exp, floor
from functools import reduce
from operator import add

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .auction import _JUNK
from .daily_patterns import _bars, _count, _fmt, _number, _positive
from .frontier import _SCAN, _bins, _predict_scan
from .pipeline import _check, _fingerprint, _text
from .pool_filters import _board
from .pool_receipt import identities, market_receipt, sequence, sector_roles
from .wash import _rounded


RELAY_SCAN_FIELDS = ("boards", "experience", "market_inputs")
_FIRST, _RELAY, _SECOND = "一进二", "连板接力", "二进三"


def _fields(obj, fields):
    _check(isinstance(obj, dict) and obj.keys() == set(fields.split()), "接力原始证据字段不符")


def _mean(values):
    # Match the original ordered binary64 additions, including on Python 3.12+.
    return reduce(add, values, 0.) / len(values)


def _base(bars, board, sector_count, rising_pct):
    """Use the unadjusted close, original share volumes and actual first seal."""
    ends = [float(r["close"]) for r in bars[-20:]]
    price = ends[-1]
    volumes = sorted(float(r["volume"]) for r in bars[-20:])
    ratio = _rounded(float(bars[-1]["volume"]) / volumes[10], 2)
    tops = [float(r["high"]) for r in bars[-20:]]
    lows = [float(r["low"]) for r in bars[-20:]]
    top, bottom = max(tops), min(lows)
    position = _rounded((price - bottom) / (top - bottom) * 100, 1) if top > bottom else None
    typical = [(h+l+c)/3 for h, l, c in zip(tops[-14:], lows[-14:], ends[-14:])]
    avg = _mean(typical)
    deviation = _mean([abs(x - avg) for x in typical])
    cci = _rounded((typical[-1] - avg) / (.015 * deviation), 1) if deviation else None
    n, cap, amount, seal, turnover = (board[k] for k in ("streak", "cap", "amount", "seal", "turnover"))
    strength = _rounded(float(seal) / float(cap) * 100, 2)
    z = -2.1 + .55 * (n - 1)
    z += 2 * min(float(seal) / float(amount), 1)
    z += 2.2 * min(strength, .6)
    z -= 1 if cap >= 50_000_000_000 else .5 if cap >= 10_000_000_000 else 0
    if position is not None and 30 <= position <= 70:
        z -= .6
    if 0 < ratio < .8:
        z += .4
    if rising_pct >= 75:
        z -= .25
    if n > 1 and ends[-2] < ends[-3] and price >= tops[-2]:
        z -= .5
    if (float(bars[-1]["open"]) / ends[-2] - 1) * 100 > 1:
        z += .2
    day = date.fromisoformat(bars[-1]["trade_date"])
    z += .2 if day.day <= 5 else 0
    z += {0: -.15, 4: .25}.get(day.weekday(), 0)
    if cci is not None:
        z += .1 if cci > 150 else -.2 if cci <= 50 else 0
    clock = parse_timestamp(board["first_at"]).astimezone(CHINA)
    minute = 60 * clock.hour + clock.minute
    z += .1 if 565 <= minute <= 600 else -.2 if 780 <= minute < 840 else 0
    z -= .3 * board["breaks"]
    z += .16 * min(sector_count, 8)
    z += .3 if 5 <= turnover <= 20 else .15 if turnover < 1 else -.4 if turnover > 35 else 0
    if price > _rounded(_mean(ends[-5:]), 2):
        z += .2
    # Very many breaks give the same rounded value without overflowing exp().
    return 0 if z < -10 else int(_rounded(100 / (1 + exp(-z)), 0))


def _adjust(base, board, role, sector_count, mood, height, strength, inflow):
    n, seal, turnover = (board[k] for k in ("streak", "seal", "turnover"))
    score = base + mood
    if n == 1:
        score += 8 if board["breaks"] == 0 else 0
        score += 6 if seal >= 1e8 else 3 if seal >= 5e7 else 0
        score += {"龙头": 5, "龙二": 4, "中军": 2}.get(role, 0)
        score += 3 if 3 <= turnover <= 15 else -4 if turnover > 25 else -2 if 0 < turnover < 2 else 0
        score += 4 if sector_count >= 5 else 2 if sector_count >= 3 else 0
        score += 4 if strength >= 60 else 1 if strength >= 40 else 0
    else:
        score -= 3 * (n - 1)
        score += 6 if board["breaks"] == 0 else 0
        score += 4 if seal >= 1e8 else 0
        score += {"龙头": 4, "龙二": 3}.get(role, 0)
        score += 2 if 3 <= turnover <= 15 else -3 if turnover > 25 else 0
        score += 3 if sector_count >= 5 else 0
        score -= 10 if n == 3 and height < 7 else 0
        score += 3 if strength >= 60 else 1 if strength >= 40 else 0
    score += 2 if board["amount"] >= 5e8 else 0
    score += 2 if board["eligible_flow"] and board["main_pct"] > 0 else 0
    score += 2 if inflow >= 1e8 else 0
    return min(92, max(15, score))


def _themes(boards):
    """Use the effective group and theme at that close, including the original tie order."""
    roles = sector_roles((k, b["group"], b["streak"], b["amount"]) for k, b in boards.items())
    weights, rules, themes = defaultdict(int), {}, defaultdict(list)
    for b in boards.values():
        group, rule = b["group"], b["sector_scope"]
        _check(rules.setdefault(group, rule) == rule, "同一接力板块的原始分类冲突")
        if rule == "included":
            weights[group] += b["streak"] + 2
        themes[b["theme"]].append(b)
    leaders = set(sorted(weights, key=weights.get, reverse=True)[:5])
    strength = {}
    for name, group in themes.items():
        n = len(group)
        height = max(x["streak"] for x in group)
        deputy = sum(x["streak"] >= 2 for x in group) >= 2
        seal = sum(x["seal"] for x in group)
        net = sum(x["main_inflow_cny"] for x in group)
        points = 40 if n >= 15 else 32 if n >= 10 else 24 if n >= 6 else 16 if n >= 4 else 8 if n >= 2 else 3
        points += (20 if n >= 3 else 12) if deputy else (8 if n >= 3 else 5)
        points += 20 if height >= 5 else 16 if height == 4 else 12 if height == 3 else 6 if height == 2 else 0
        points += 10 if seal >= 5e8 else 7 if seal >= 2e8 else 4 if seal >= 1e8 else 2 if seal >= 5e7 else 0
        points += 10 if net >= 5e8 else 7 if net >= 2e8 else 4 if net >= 5e7 else 2 if net > 0 else 0
        strength[name] = points, net
    return roles, leaders, strength


def _environment(source, day):
    _fields(source, "trade_date beta_source beta_pct top_ratio_source top_ratio_pct evidence_ref")
    _check(source["trade_date"] == day and _text(source["evidence_ref"])
           and source["beta_source"] in ("breadth_mean", "daily_beta")
           and source["top_ratio_source"] in ("observed", "absent"), "接力环境须有当日实际取值依据")
    beta = _number(source["beta_pct"])
    ratio = _count(source["top_ratio_pct"])
    # The two original call sites consume the TOP-LEVEL ratio, not the
    # date-indexed breadth. A proven absent read does not trigger the penalty.
    _check(beta is not None and (ratio is None) == (source["top_ratio_source"] == "absent")
           and (ratio is None or ratio <= 100), "接力市场读数与原取值路径冲突")
    return (-4 if beta <= -1.5 else 3 if beta >= 1.5 else 0), ratio or 0


def _experience(proof, cutoff):
    if proof is None:
        return None
    _fields(proof, "target labels_through known_at evidence_ref buckets")
    _check(proof["target"] == "ztNext" and _text(proof["evidence_ref"])
           and parse_timestamp(proof["labels_through"]) <= parse_timestamp(proof["known_at"]) <= cutoff,
           "接力必须使用同目标且已经成熟的历史统计")
    records = sequence(proof["buckets"])
    if records is None:
        return None
    result = {}
    for item in records:
        _fields(item, "group center hits samples days")
        group, center = item["group"], _count(item["center"])
        n, days, hits = (_count(item[k]) for k in ("samples", "days", "hits"))
        _check(group in ("未启动类", "全部") and center in (40, 50, 60, 70, 80)
               and (group, center) not in result and None not in (n, days, hits)
               and 0 < days <= n and hits <= n, "接力经验档重复或样本数不符")
        result[group, center] = n, days, floor(hits / n * 100 + .5)
    return result


def _fusion(score, shift, table):
    center = max(40, min(80, (score + 5) // 10 * 10))
    adjusted = min(100, max(0, score + max(-12, min(12, _rounded(shift, 1)))))
    for source in ("未启动类", "全部"):
        n, days, pct = table.get((source, center), (0, 0, 0))
        if not (n >= 20 and days >= 5 or n >= 150 and days >= 3
                or n >= 80 and days >= 2 and center - pct >= 25):
            continue
        weight = max(.35, min(.75, n / (n + 120)))
        penalty = .9 if pct < 40 and score > 50 else 1
        if score - pct > 25:
            penalty *= .92
        value = (weight * pct + (1 - weight) * adjusted) * penalty
        return floor(value + .5), f"{source}同档 {n} 条，覆盖 {days} 日"
    return floor(adjusted + .5), "已核同档无可用经验"


def _shift(proof, row, bars, frontier, model_id, cutoff):
    if proof is None:
        return None
    _fields(proof, "state model_digest evidence_ref")
    _check(_text(proof["evidence_ref"]) and proof["state"] in ("used", "not_used"),
           "需核实接力原模型是否在当时使用")
    if proof["state"] == "not_used":
        _check(proof["model_digest"] is None, "未用模型与摘要冲突")
        return 0
    if not model_id:
        return None
    digest, known = model_id
    _check(proof["model_digest"] == digest and known <= cutoff
           and frontier["signals"].get(row["entity_id"]) == row["signal_id"], "接力所用模型与同批原件或时点不符")
    if len(bars) < 60 or any(not v["limit_pct"] or v["pct"] is None for v in bars):
        return None
    prediction = _predict_scan(frontier["models"][_SCAN], _bins(_SCAN, bars), 1)
    if prediction is None:
        return None
    return (prediction[0] - prediction[1]) * 100


def _window(run, row, history):
    from .pool_archive import _previous
    if not history or len(history) < 25:
        return None
    end = history[-1]
    _check(end["snapshot_id"] == row["snapshot_id"] and end["entity_id"] == row["entity_id"],
           "接力日线窗口未绑定原信号快照")
    bars = _bars(history[-60:], row, run["trade_date"], parse_timestamp(run["as_of"]))
    if len(bars) < 25 or not all(x["volume"] for x in bars[-20:]):
        return None
    _check(all(left["trade_date"] == _previous(right["trade_date"]) and left["close"] == right["prior"]
               for left, right in zip(bars, bars[1:])), "接力窗口缺交易日或适用前收断开")
    return bars


def _receipts(run, p, rows, seals, session, histories):
    records = sequence(p["boards"])
    if records is None:
        return None
    _check(all(isinstance(v, dict) and "entity_id" in v for v in records), "接力名单缺证券身份")
    order = [v["entity_id"] for v in records]
    _check(identities(order) == seals and order == p["current_seals"]["items"], "接力封板原序或名单冲突")
    tape = {r["entity_id"]: r for r in session["rows"]} if session else {}
    now = parse_timestamp(run["as_of"])
    known = parse_timestamp(p["known_at"])
    result, heights = {}, defaultdict(int)
    for key, seen in tape.items():
        if key in rows and seen.get("kind") == "close" and seen.get("price"):
            _check(not (seen.get("relay") or {}).get("confirmed_close") or key in seals,
                   "接力全量榜漏列已核实的封板")
    for item in records:
        _fields(item, "entity_id streak sector group sector_scope theme basis_ref main_inflow_cny "
                      "main_pct eligible_flow shape")
        key = item["entity_id"]
        row, observed = rows[key], tape.get(key)
        level = _board(row, observed, now)
        if level is None:
            return None
        _check(level and _count(item["streak"]) == level
               and row["sector"] == item["sector"] == observed["sector"] and row["name"] == observed["name"]
               and _positive(observed["price"]) == _positive(row["price"])
               and _positive(observed["prior"]) == _positive(row["prior"])
               and parse_timestamp(observed["source_time"]) <= known
               and (run["mode"] == "historical" or parse_timestamp(observed["received_time"]) <= known),
               "同股接力与收盘价、梯队或已知时点冲突")
        if any(item[k] is None or item[k] == "未知" for k in ("group", "theme", "basis_ref", "sector_scope")):
            return None
        _check(all(_text(item[k]) for k in ("group", "theme", "basis_ref"))
               and item["sector_scope"] in ("included", "region", "excluded"), "接力板块分类或主题依据无效")
        amount = _positive(row.get("amount"))
        flow, share = map(_number, (item["main_inflow_cny"], item["main_pct"]))
        eligible = item["eligible_flow"]
        if amount is None or flow is None or eligible is None or eligible is True and share is None:
            return None
        _check(type(eligible) is bool and abs(flow) <= amount
               and (share is None or abs(share) <= 100 and share * flow >= 0), "接力资金与成交额或方向冲突")
        board = observed["relay"]
        height = (run.get("rotation_evidence") or {}).get("previous_streaks", {}).get(key)
        _check(height in (None, level - 1), "接力与前日梯队冲突")
        window = histories.get(key) or []
        for offset, prior in enumerate(reversed(window[:-1]), 1):
            if offset > level:
                break
            if prior.get("upper_limit") is not None:
                _check((_positive(prior["close"]) == _positive(prior["upper_limit"])) == (offset < level),
                       "接力板次与同库相邻交易日的收盘限价不符")
        heights[row["sector"]] = max(heights[row["sector"]], level)
        result[key] = dict(item, seal=_positive(row["price"]) * board["seal_shares"],
                          first_at=board["first_at"], breaks=board["breaks"], amount=amount,
                          turnover=_number(row.get("turnover")), main_pct=share, main_inflow_cny=flow,
                          cap=_positive((row.get("bar") or {}).get("float_cap_cny")),
                          blocked=observed["status"] == "风险拦截" or row["status"] == "blocked")
    _check(all(tape[k]["relay"]["sector_streak"] == heights[b["sector"]] for k, b in result.items()),
           "接力板块梯队与同批全量封板名单不符")
    return result


def _missing(run, why):
    names = (_FIRST, _RELAY, _SECOND)
    return {name: ([], len(run["rows"])) for name in names}, {name: dict(reason=why) for name in names}


def prepare_relay(run, packet, *, session, histories):
    """Check the closing roster and derive the original mainline once per batch."""
    source = market_receipt(run, packet, RELAY_SCAN_FIELDS)
    breadth = run.get("breadth") or {}
    if not source or not breadth or breadth["universe_size"] != breadth["qualified_observed"]:
        return dict(reason="缺当日完整市场覆盖或收盘封板原序")
    p, rows, seals = source
    boards = _receipts(run, p, rows, seals, session, histories)
    if boards is None:
        return dict(reason="缺同批收盘封板、梯队、有效归属或资金原件")
    roles, leaders, themes = _themes(boards)
    return dict(payload=p, rows=rows, boards=boards, roles=roles, leaders=leaders, themes=themes)


def relay_scan(run, packet, *, session, member, histories, frontier, model_receipt, prepared=None):
    """Compute both rankings once. Second-to-third never receives an independent slot."""
    if prepared is None:
        prepared = prepare_relay(run, packet, session=session, histories=histories)
    if "reason" in prepared:
        return _missing(run, prepared["reason"])
    p, rows, boards = prepared["payload"], prepared["rows"], prepared["boards"]
    _check(p is packet["payload"] and all(rows.get(r["entity_id"]) is r for r in run["rows"]),
           "接力主线与本批原件不符")
    roles, leaders, themes = prepared["roles"], prepared["leaders"], prepared["themes"]
    height = max((b["streak"] for b in boards.values()), default=0)
    exposure = _environment(p["market_inputs"], run["trade_date"]) if p["market_inputs"] is not None else None
    known = parse_timestamp(p["known_at"])
    table = _experience(p["experience"], known)
    if exposure and p["market_inputs"]["beta_source"] == "breadth_mean":
        _check(len(rows) >= 200, "当日宽度均值需要至少 200 个有效报价")
    model_id = None
    if frontier and frontier["complete"] and _SCAN in frontier["models"] and model_receipt:
        model = model_receipt["payload"]
        model_id = _fingerprint(model["models"][_SCAN]), parse_timestamp(model["known_at"])
    facts, ranks, gaps = {}, defaultdict(list), defaultdict(int)
    for key, board in boards.items():
        row = rows[key]
        n = board["streak"]
        pool = _FIRST if n == 1 else _RELAY
        why = [f"当日 {n} 板，市场最高 {height} 板"]
        fact = dict(signal_id=row["signal_id"], hit=False, reasons=why)
        facts[key] = fact
        if n > 3 or _JUNK.search(row["name"]):
            why.append("仅核首板、二板和三板，排除原简称风险标记")
            continue
        role, _, count = roles[key]
        strength, inflow = themes[board["theme"]]
        top = board["group"] in leaders or board["theme"] in leaders
        why.append(f"{board['group']}封板 {count} 只，{role or '角色待核'}，{board['theme']}主线强度 {strength}")
        if not top and strength < 40:
            why.append("未入主流前五且主线强度不足 40")
            continue
        if role is None:
            why.append("同板块关键量额并列，无法确认角色加分")
            fact["hit"] = None
            gaps[pool] += 1
            continue
        bars = _window(run, row, histories.get(key))
        if not (exposure and table is not None and bars and board["cap"] and board["turnover"] is not None):
            why.append("缺原市场读数、成熟经验、流通市值、换手或连续 25 根日线")
            gaps[pool] += 1
            fact["hit"] = None
            continue
        shift = _shift(board["shape"], row, bars, frontier, model_id, known)
        if shift is None:
            why.append("缺当时的模型使用凭据或相应连续量价与统计")
            gaps[pool] += 1
            fact["hit"] = None
            continue
        mood, rising = exposure
        base = _base(bars, board, count, rising)
        local = _adjust(base, board, role, count, mood, height, strength, inflow)
        score, evidence = _fusion(local, shift, table)
        if n == 3 and height < 7:
            why.append("三板且市场最高不足七板，局部调整扣 10 分")
        shape = "原件确认未用形态修正" if board["shape"]["state"] == "not_used" else (
            f"形态修正 {min(12, max(-12, _rounded(shift, 1))):+g} 分")
        why.extend([f"开板 {board['breaks']} 次，封单 {_fmt(board['seal'])} 元，{shape}",
                    f"基础 {base}，调整后 {local}，{evidence}，研究排序分 {score}"])
        if score < 55:
            why.append("未到排序门槛 55")
            continue
        ranks[pool].append((score, key))
    values, details = {}, {}
    for name, size in ((_FIRST, 8), (_RELAY, 6)):
        active, inactive = [], []
        ordered = sorted(ranks[name], key=lambda x: (-x[0], x[1].split(":")[-1]))
        for i, (score, key) in enumerate(ordered, 1):
            fact, board, row = facts[key], boards[key], rows[key]
            if gaps[name]:
                fact["hit"] = None
                fact["reasons"].append("同榜仍有缺证，不能确定名次")
                continue
            if i > size:
                fact["reasons"].append(f"原排名第 {i}，超出前 {size}")
                continue
            fact["hit"] = not board["blocked"]
            fact["reasons"].append(f"原排名第 {i}" + ("，风险否决，不递补" if board["blocked"] else ""))
            item = member(row, fact["reasons"])
            item.update(formal=False, active=fact["hit"], rank=i, level=board["streak"],
                        target_level=board["streak"] + 1, ranking_score=score)
            (active if fact["hit"] else inactive).append(item)
        why = ("原首板取前八" if name == _FIRST else "原二、三板合排前六")
        if gaps[name]:
            why += f"，同榜 {gaps[name]} 只缺证，未定榜"
        why += "。仅为收盘研究，排序分未经独立校准"
        missing = len(rows) if gaps[name] else 0
        values[name] = active, missing
        details[name] = dict(reason=why, inactive=inactive, screen=[
            fact for k, fact in facts.items() if (boards[k]["streak"] == 1) == (name == _FIRST)])
        if name == _RELAY:
            values[_SECOND] = [x for x in active if x["level"] == 2], missing
            details[_SECOND] = dict(reason="仅取同一接力榜的二板记录，沿用原名次",
                                    inactive=[x for x in inactive if x["level"] == 2])
    return values, details
