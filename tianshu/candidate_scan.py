"""Raw candidate scan from the verified daily series and ordered roster.

Independent calculations for V6_BO 9afcee50, candidate-scan-coverage.js 62–116,
analysis.js 214–320, 801–851, 1311–1402, 1569–1680, bazi.js 36–394 and
server.js 5500–5856. Only the verified same-batch frontier model may adjust
this read-only research projection. No path adjustments or vendor access.
"""

from collections import defaultdict
from datetime import date
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from math import floor
import re

from contracts.daily_eligibility import warning_name
from contracts.observation import parse_timestamp
from .daily_patterns import _bars, _number, _positive, _profit_info
from .facts import _check, _previous, _text
from .pool_receipt import identities, sequence
from .frontier import _SCAN, _bins, _predict_scan
from .volume_profile import _profile, _rounded, _volumes


class MissingScan(ValueError):
    """A complete candidate universe could not be established."""


def _need(value, message):
    if value is None:
        raise MissingScan(message)
    return value


def _fixed(x, places=1):
    return _rounded(x, places)


def _average(values):
    return sum(values) / len(values)


def _gain(row):
    return 100 * (_positive(row["price"]) / _positive(row["prior"]) - 1)


def _listed(item, earliest):
    listed = date.fromisoformat(_need(item["listed_on"], "缺上市日期"))
    _check(listed.isoformat() == item["listed_on"] and item["listed_on"] <= earliest,
           "上市日期晚于同股日线或格式不符")
    return listed


def prescreen(rows, receipts, day):
    """Union of four stable rankings. Preserve input order on tied ranks."""
    by_key = {row["entity_id"]: row for row in rows}
    roster = identities([item["entity_id"] for item in receipts])
    _check(roster <= by_key.keys() and len({k[-6:] for k in roster}) == len(roster), "初筛名册重复或不符")
    if roster != by_key.keys():
        raise MissingScan("缺完整初筛名册")
    eligible = []
    for item in receipts:
        key = item["entity_id"]
        row = by_key[key]
        listed = _listed(item, day)
        age = (date.fromisoformat(day) - listed).days
        cap = _need(_positive(item["float_cap_cny"]), "缺原始流通市值")
        bar_cap = _positive((row.get("bar") or {}).get("float_cap_cny"))
        _check(bar_cap is None or bar_cap == cap, "初筛流通市值与日线冲突")
        name = row["name"]
        if (warning_name(key, name) or re.search(r"^(?:S|\*ST)|退", name, re.I)
                or "N" in name or "C " in name or age < 30
                or key[-6:].startswith(("30", "68")) or cap < 4_000_000_000):
            continue
        turn = _need(_number(row.get("turnover")), "缺全量换手")
        _check(turn >= 0, "初筛换手为负")
        net = _need(_number(item["main_inflow_cny"]), "缺全量主力净额")
        eligible.append((key, turn, net, _gain(row)))
    result = {}
    for group, column, descending, size in (
        (eligible, 1, True, 300), (eligible, 2, True, 200),
        ([r for r in eligible if 0 < r[3] <= Fraction(19, 2)], 3, True, 150),
        ([r for r in eligible if r[3] < 0], 3, False, 220),
    ):
        for item in sorted(group, key=lambda r: r[column], reverse=descending)[:size]:
            result[item[0]] = None
    return list(result)


def _ema(values, window):
    weight = 2 / (window + 1)
    result = [values[0]]
    for value in values[1:]:
        result.append(value * weight + result[-1] * (1 - weight))
    return result


def _paths(bars, turnover_rank, profit, seals, main, weighted_flow):
    close = [b["close"] for b in bars]
    pct = [b["pct"] for b in bars]
    volume = [b["volume"] for b in bars]
    price = close[-1]
    above = price > _fixed(_average(close[-5:]), 2)
    dif = [a-b for a, b in zip(_ema(close, 12), _ema(close, 26))]
    dea = _ema(dif, 9)
    # The reference buckets weeks from the Unix epoch, not ISO Mondays.
    weeks = {}
    for b in bars:
        weeks[(date.fromisoformat(b["trade_date"]) - date(1970, 1, 1)).days // 7] = b["close"]
    weekly = list(weeks.values())
    platform = bars[-11:-1]
    low = min(b["low"] for b in platform)
    tests = {
        "温和连阳": profit >= 70 and sum(p > 0 for p in pct[-5:]) >= 3,
        "高换手": profit >= 70 and turnover_rank <= 300,
        "涨停基因": profit >= 85 and seals >= 2,
        "碎阳向上": above and sum(0 < p <= 5 for p in pct[-8:]) >= 5
                  and 2 <= sum(pct[-8:]) <= 15 and max(pct[-8:]) <= 6,
        "低位启动": above and price / min(b["low"] for b in bars) < 1.2 and sum(pct[-3:]) > 4
                  and volume[-1] >= 1.5 * volume[-2],
        "MACD水上金叉": dif[-2] <= dea[-2] and dif[-1] > dea[-1] > 0,
        "周线金叉": len(weekly) >= 11 and _average(weekly[-5:]) > _average(weekly[-10:])
                  and _average(weekly[-6:-1]) <= _average(weekly[-11:-1]),
        "横盘放量": (max(b["high"] for b in platform) - low)/low < .25
                  and volume[-1] >= 1.6 * _average(volume[-6:-1]),
        "筹码峰<11%": profit < 11,
        "主力吸筹": weighted_flow > 0 and sum(pct[-3:]) < 6,
        "大单流入": main >= 8 and 0 < pct[-1] < 7,
    }
    return [name for name, hit in tests.items() if hit]


def _direction(bars, threshold):
    up = [b["volume"] for b in bars[-10:] if b["pct"] > threshold]
    down = [b["volume"] for b in bars[-10:] if b["pct"] < -threshold]
    return up, down


def _score(bars, rank, profit, main, flow):
    today = bars[-1]
    pct, turn = today["pct"], today["turnover"]
    zt = [b["pct"] >= b["limit_pct"] - .3 for b in bars[-90:]]
    n90, n5 = sum(zt), sum(zt[-5:])
    last = [b["pct"] for b in bars[-3:]]
    up = sum(x > 0 for x in last)
    ratio = today["volume"] / _average([b["volume"] for b in bars[-6:-1]])
    detail = {
        "3日上涨": (10 if sum(last) <= 12 else 4) if up == 3 else 6 if up == 2 else 0,
        "3日最大涨幅": 8 if max(last) <= 7 else 4 if max(last) <= 9.9 else 0,
        "获利筹码": 15 if profit >= 85 else 11 if profit >= 70 else 6 if profit >= 50 else 0,
        "换手排名": 12 if rank <= 100 else 7 if rank <= 300 else 4 if rank <= 600 else 0,
        "90日涨停": min(3, n90)*3,
        "主力净占比": 14 if main >= 10 else 11 if main >= 5 else 6 if main > 0 else 0,
        "涨幅": 10 if 2 <= pct <= 7 else 5 if 0 < pct < 2 else 0,
        "今日换手": 5 if 3 <= turn <= 20 else 0,
        "近5日涨停": 10 if n5 >= 2 else 6 if n5 else 0,
        "量能比": 5 if ratio <= .7 else 3 if ratio <= 1.3 else 1 if ratio <= 2.5 else 0,
    }
    weighted = sum(.6*m + b + s for m, b, s in flow)
    paths = _paths(bars, rank, profit, n90, main, weighted)
    volumes = [b["volume"] for b in bars]
    verdict = _volumes(volumes, [b["pct"] for b in bars])[-1]
    chip = 2*_profile([b["close"] for b in bars], volumes) + {"bad": -4, "warn": -2}.get(verdict, 0)
    low = 8 if {"筹码峰<11%", "低位启动", "周线金叉"}.intersection(paths) else 0
    base = min(100, sum(detail.values()))
    score = min(100, max(0, base + chip) + low)
    focused = bool(paths) and all(b["pct"] < b["limit_pct"] - 1 for b in bars[-5:])
    return dict(points=detail, base=base, chip=chip, low=low, score=score, paths=paths,
                focused=focused, profit_ratio=str(_fixed(profit)), zt90=n90, turnover_rank=rank)


def _position(bars, ma, rising, above, drawdown, gain, volume_ratio, sealed):
    price = bars[-1]["close"]
    base = bars[-6]["close"]
    acceleration = _fixed((price - base)/base*100) >= 15 or _fixed((price - ma)/ma*100) >= 18
    near = drawdown <= 6
    stage, score = "趋势中继", 50
    if acceleration:
        stage, score = ("高位加速", 22) if near else ("拉升中", 40)
    if price > 1.005 * max(b["high"] for b in bars[-21:-1]) and (drawdown > 12 or near and not acceleration):
        stage = "启动位"
        score += 20 + (6 if volume_ratio >= 1.3 else -6 if volume_ratio < 1 and not sealed else 0)
    low = min(b["low"] for b in bars[-10:])
    if (stage == "趋势中继" and gain >= 8 and max(b["high"] for b in bars[-10:])/low - 1 <= .18
            and low >= ma*.95 and volume_ratio < 1.1):
        stage, score = "洗盘位", score + 14
    if stage == "趋势中继" and above and drawdown > 25:
        stage, score = "底部蓄势", score + 2
    if not above and not rising:
        stage, score = "破位整理", score - 20
    return stage, score


def _gate(bars, flow, leaders):
    close = [b["close"] for b in bars]
    last, price = bars[-1], close[-1]
    ma5, ma10, ma20, ma60 = (_average(close[-n:]) for n in (5, 10, 20, 60))
    rising = ma20 >= .998 * _average(close[-21:-1])
    top = max(b["high"] for b in bars[-60:])
    low = min(b["low"] for b in bars[-10:])
    drawdown = _fixed((top - price)/top*100)
    gain = _fixed((price-close[-21])/close[-21]*100)
    ratio = _fixed(last["volume"]/_average([b["volume"] for b in bars[-20:]]), 2)
    trend = 50 + (18 if ma5 > ma10 > ma20 else -18 if ma5 < ma10 < ma20 else 0)
    trend += (10 if rising else -12) + (6 if price > ma60 else -6)
    trend += 10 if low >= .97*ma20 else -12 if low < .9*ma20 else 0
    if drawdown > 35:
        trend -= 14
    if (last["high"] - max(last["open"], price))/last["high"]*100 >= 3 and last["pct"] > 3:
        trend -= 8
    trend += 10 if len(leaders) >= 2 else 2 if leaders else 0
    trend += 4 if leaders and max(leaders) >= 5 else 0
    net = [v[0] for v in flow]
    fund = 50 + (16 if sum(net) > 0 else -18 if sum(net) < 0 else 0)
    fund += 8 if min(net) > 0 else -8 if max(net) < 0 else 0
    seals = [b["pct"] >= b["limit_pct"] - .3 for b in bars[-20:]]
    big = sum(b["pct"] >= 5 and not sealed for b, sealed in zip(bars[-20:], seals))
    fund += 12 if sum(seals) >= 2 else 7 if any(seals) else 8 if big >= 3 else 3 if big else 0
    if any(a["pct"] < -2 and b["pct"] > 1.5 for a, b in zip(bars[-11:], bars[-10:])):
        fund += 8
    fund += 8 if ratio >= 1.5 and last["pct"] > 0 else -4 if ratio < .7 and not seals[-1] else 0
    if drawdown <= 6 and gain >= 15:
        fund -= 8
    rounded = _fixed(ma20, 2)
    stage, position = _position(bars, rounded, rising, price > ma20, drawdown, gain, ratio, seals[-1])
    support = 50
    up, down = _direction(bars, .5)
    if min(len(up), len(down)) >= 2:
        support += 16 if _average(down) < .8*_average(up) else -14 if _average(down) > 1.2*_average(up) else 0
    support += 12 if low >= .98*rounded else -10 if low < .92*rounded else 0

    def shadow(b):
        return (min(b["close"], b["open"]) - b["low"])/b["high"]*100
    if last["high"] > last["low"]:
        location = (price - last["low"])/(last["high"] - last["low"])
        support += 14 if location >= .7 and shadow(last) >= 1.5 else -12 if location <= .3 else 0
    support += 10 if sum(shadow(b) >= 2 for b in bars[-10:]) >= 3 else 0
    dims = {k: min(100, max(0, v)) for k, v in
            dict(trend=trend, fund=fund, position=position, support=support).items()}
    total = 3*(dims["trend"] + dims["fund"]) + 2*(dims["position"] + dims["support"])
    cap = {"高位加速": 520, "破位整理": 450}
    return dict(dims=dims, stage=stage, gate_tenths=min(cap.get(stage, 1000), total), veto=stage in cap)


def _funds(row, item, bars):
    flows = _need(item["funds"], "缺三日资金原件")
    _check(isinstance(flows, list) and len(flows) == 3, "资金窗口必须为相邻三日")
    flow = []
    fields = ("main_net_cny", "big_net_cny", "super_net_cny")
    for raw, bar in zip(flows, bars[-3:]):
        _check(isinstance(raw, dict) and raw.keys() == {"trade_date", *fields}
               and raw["trade_date"] == bar["trade_date"], "资金窗口与本批日期冲突")
        values = tuple(_need(_number(raw[k]), "三日大单资金缺证") for k in fields)
        if bar["amount"] is not None:
            _check(all(abs(n) <= bar["amount"] for n in values), "资金净额超出对应交易日成交额")
        flow.append(values)
    _check(flow[-1][0] == _number(item["main_inflow_cny"]), "当日主力净额与三日窗口冲突")
    main = _need(_number(item["main_pct"]), "主力净占比缺证")
    amount = _need(_positive(row.get("amount")), "缺本次成交额")
    _check(all(abs(n) <= amount for n in flow[-1]), "资金净额超出当日成交额")
    _check(abs(main) <= 100 and abs(main-flow[-1][0]*100/amount) <= Fraction(1, 200), "主力净占比与成交额冲突")
    # Missing history must not mask a conflicting current receipt.
    if any(b["amount"] is None for b in bars[-3:]):
        raise MissingScan("缺三日资金对应的成交额")
    return main, flow


def closing_funds(row, item, history, day, cutoff):
    """Check raw yuan against this stock's three closes, before any float conversion."""
    if item.get("listed_on") is None:
        return {}
    _listed(item, history[0]["trade_date"] if history else day)
    bars = _bars(history[-3:], row, day, cutoff)
    if len(bars) != 3:
        return {}
    _check(item["entity_id"] == row["entity_id"] and
           all(a["trade_date"] == _previous(b["trade_date"]) for a, b in zip(bars, bars[1:])),
           "资金原件与连续交易日或证券不符")
    try:
        _funds(row, item, bars)
    except MissingScan:
        return {}
    with localcontext(Context(prec=544)):
        total = sum(Decimal(f["main_net_cny"]) for f in item["funds"])
    values = dict(main_inflow_cny=Decimal(item["main_inflow_cny"]), main_inflow_3d_cny=total)
    if _positive(item["float_cap_cny"]) is not None:
        values["float_cap_cny"] = Decimal(item["float_cap_cny"])
    return values


def _window(row, item, history, day, cutoff, stats):
    bars = _bars(history[-95:], row, day, cutoff)
    if len(bars) != 95 or any(not b["volume"] or b["turnover"] is None or not b["limit_pct"]
                              or not b["prior"] for b in bars):
        raise MissingScan("缺同股完整95日不复权日线、换手或适用限幅")
    _listed(item, bars[0]["trade_date"])
    for a, b in zip(bars, bars[1:]):
        _check(a["trade_date"] == _previous(b["trade_date"]) and a["close"] == b["prior"],
               "精选窗口价格或日历断档")
    main, flow = _funds(row, item, bars)
    profit, _ = _profit_info(bars, {})
    if stats is not None and not bars[-1]["amount"]:
        raise MissingScan("缺学习模型实测成交额")
    prediction = _predict_scan(stats, _bins(_SCAN, bars), 2) if stats is not None else None
    numeric = [{k: float(v) if isinstance(v, Fraction) else v for k, v in b.items()} for b in bars]
    return numeric, float(profit), float(main), [tuple(map(float, line)) for line in flow], prediction


def observed_bar(q, day):
    """An unfinished candle, never persisted as a closing record."""
    return dict(entity_id=q["entity_id"], trade_date=day, as_of=q["source_time"],
                prior=q["reference_close_cny"], open=q["open_cny"], high=q["high_cny"],
                low=q["low_cny"], close=q["price_cny"], amount=q["amount_cny"],
                turnover=q["turnover_pct"], volume=q["volume_shares"], limit_pct=q["limit_pct"])


def intraday_scan(raw, quotes, histories, day, stamp):
    """Resolve a momentum tie from the same observed prices, never a later publication."""
    _check(isinstance(raw, dict) and raw.keys() == {"model_state", "known_at", "evidence_ref", "universe"}
           and _text(raw["evidence_ref"]), "盘中原始扫描须有当批依据，不接受候选评分")
    cutoff = parse_timestamp(stamp)
    known = parse_timestamp(raw["known_at"])
    _check(known <= cutoff and all(parse_timestamp(q["received_time"]) <= known for q in quotes.values()),
           "盘中原始扫描须在全部实收后、筛选前可知")
    items = _need(sequence(raw["universe"]), "缺盘中有序初筛名册")
    _check(all(isinstance(i, dict) and i.keys() == {"entity_id", "listed_on", "funds"} for i in items),
           "盘中名册只接收证券、上市日及原始三日资金")
    keys = identities([i["entity_id"] for i in items])
    _check(keys <= quotes.keys(), "盘中原始扫描存在异股")
    if keys != quotes.keys():
        raise MissingScan("盘中初筛名册不完整")
    if raw["model_state"] != "cold":
        raise MissingScan("缺盘中同刻模型前态，不可替换为冷启动")
    inputs, rows, sealed = [], {}, set()
    for item in items:
        key = item["entity_id"]
        q = quotes[key]
        if q["seal_shares"]:
            sealed.add(key)
        bar = observed_bar(q, day)
        rows[key] = dict(entity_id=key, name=q["name"], sector=q["sector"], bar=bar,
                         price=bar["close"], prior=bar["prior"], amount=bar["amount"], turnover=bar["turnover"])
        inputs.append(dict(item, main_inflow_cny=q["main_net_cny"], main_pct=q["main_pct"],
                           float_cap_cny=q["float_cap_cny"]))
    run = dict(trade_date=day, as_of=stamp, rows=list(rows.values()))
    request = dict(model_state="cold", universe=dict(items=inputs, count=len(inputs)))
    result = rebuild(run, request, rows, sealed, histories, provisional=True)
    # Never expose provisional daily paths or focus decisions as a publication.
    return {c["entity_id"]: (float(c["score"]), float(c["profit_ratio"]), c["zt90"])
            for c in result["published"]}


def rebuild(run, raw, rows, sealed, histories, frontier=None, *, provisional=False):
    """Publish once for both pools. Lack of model state never implies a cold start."""
    _check(isinstance(raw, dict) and {"universe", "model_state"} <= raw.keys() <= {
        "universe", "model_state", "preselection_state", "flow_gate"} and raw.get("preselection_state") in (None, "initial"),
        "原始扫描字段或预选前态不符")
    mode = raw["model_state"]
    if mode not in ("cold", "up3-only"):
        raise MissingScan("学习态缺已批准、可追溯的路径修正依据")
    stats = None
    if mode == "up3-only":
        if not frontier or not frontier["complete"] or _SCAN not in frontier["models"]:
            raise MissingScan("缺同批全市场扫描模型，不能把未取得模型当冷启动")
        _check(frontier["day"] == run["trade_date"] and frontier["cutoff"] == parse_timestamp(run["as_of"])
               and frontier["signals"] == {k: row["signal_id"] for k, row in rows.items()}, "学习模型与精选名册不符")
        stats = frontier["models"][_SCAN]
    inputs = _need(sequence(raw["universe"]), "缺原始有序全量行情")
    required = {"entity_id", "listed_on", "float_cap_cny", "main_pct", "main_inflow_cny", "funds"}
    _check(all(isinstance(i, dict) and i.keys() == required for i in inputs), "原始扫描须逐股提供原始字段")
    day = run["trade_date"]
    roster = prescreen(run["rows"], inputs, day)
    cutoff = parse_timestamp(run["as_of"])
    by_key = {i["entity_id"]: i for i in inputs}
    data = {}
    for k in roster:
        history = histories.get(k, [])
        if provisional:
            # Reconciliation may include today's actual close. Discard it before
            # selecting the preceding 94 completed sessions, including on replay.
            end = -1 if history and history[-1]["trade_date"] == day else len(history)
            earlier = history[:end][-94:]
            _check(all(b.get("entity_id") == k and b.get("price_basis", "unadjusted") == "unadjusted"
                       and b.get("as_of") for b in earlier), "盘中同分历史身份、价基或时点不符")
            history = [*earlier, rows[k]["bar"]]
        data[k] = _window(rows[k], by_key[k], history, day, cutoff, stats)
    leaders = defaultdict(list)
    for k in sealed:
        leaders[rows[k]["sector"]].append(_gain(rows[k]))

    def turnover(key):
        return sum(b["turnover"] for b in data[key][0][-2:])
    scored, inflow, positive = [], set(), set()
    for rank, k in enumerate(sorted(roster, key=turnover, reverse=True), 1):
        bars, profit, main, flow, prediction = data[k]
        entry = _score(bars, rank, profit, main, flow)
        entry["entity_id"] = k
        if stats is not None:
            # Model storage columns are observations, limit outcomes, up3 outcomes.
            # Only score research, never mutate the model or the formal decision.
            entry["up3_adjustment"] = None
            if prediction:
                prob, base, _ = prediction
                tenths = min(150, max(-70, floor((prob - base)*100*.8*10 + .5)))
                entry.update(up3_pct=str(_fixed(prob*100)), up3_base_pct=str(_fixed(base*100)),
                             up3_adjustment=Decimal(tenths)/10,
                             score=Decimal(min(1000, max(0, 10*entry["score"] + tenths)))/10)
        scored.append(entry)
        if flow[-1][0] > 0:
            positive.add(k)
        if k in positive or sum(f[0] for f in flow) > 0:
            inflow.add(k)

    def qualifies(item):
        paths = item["paths"]
        threshold = 58 if set(paths) - {"温和连阳", "高换手", "涨停基因"} else 65
        return paths and item["score"] >= threshold and item["entity_id"] in inflow
    # The original stable sort precedes low-position adjustments as well.
    scored.sort(key=lambda c: (c["focused"], min(100, max(0, c["base"] + c["chip"])), Decimal(c["profit_ratio"])), reverse=True)
    scored.sort(key=lambda c: (c["focused"], c["score"], Decimal(c["profit_ratio"])), reverse=True)
    chosen = [c for c in scored if qualifies(c)]
    if not chosen:
        chosen = [c for c in scored if c["score"] >= 70 and (c["paths"] or c["entity_id"] in positive)]
    survivors = []
    for c in chosen[:80]:
        key = c["entity_id"]
        bars, _, _, flow, _ = data[key]
        c.update(_gate(bars, flow, leaders[rows[key]["sector"]]))
        if not c["veto"]:
            survivors.append(c)
    survivors.sort(key=lambda c: (not c["focused"], -c["gate_tenths"], -c["score"], c["entity_id"][-6:]))
    # The original secondary fallback cannot admit unjudged securities.
    return dict(prescreen=roster, scored=scored, published=survivors[:50], sealed=sealed,
                model_state=mode, initial_preselection=raw.get("preselection_state") == "initial")
