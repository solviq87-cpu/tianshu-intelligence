"""Read-only evidence for one security. No pool membership or tracking writes.

Audited predicates at 9afcee50a5de318aa48b6bfa10e152120ec534f1, V6_BO:
server.js 8267–79, 8442–8524, 15747–16025, 16854–16926,
analysis.js 1569–1679, src/strategy/repair-pattern-research.js 314–369, 426–436,
src/strategy/volume-process-research.js 283–295.
"""

from datetime import date
from decimal import Context, Decimal, ROUND_HALF_UP
from math import isfinite, sqrt
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _quote_number
from .daily_patterns import _bars, _number, _positive
from .pipeline import _check, _text


WASH_FIELDS = ("main_pct", "main_net_cny", "super_net_cny", "big_net_cny", "flow_history",
               "market_mean_pct", "sector", "sector_hot", "negative_news")


def _rounded(value, places):
    # Source comparisons use binary64. Only the specified intermediate values
    # (moving averages and volume-profile bins) are rounded before comparison.
    return float(Decimal.from_float(float(value)).quantize(
        Decimal(1).scaleb(-places), context=Context(prec=300, rounding=ROUND_HALF_UP)))


def _avg(values):
    return sum(values) / len(values)


def _ma(closes, n):
    return _rounded(_avg(closes[-n:]), 4)


def _flow(payload, row, history, features, day, cutoff):
    _check(payload.keys() == {"entity_id", "batch_id", "trade_date", "upstream", "known_at",
                              "evidence_ref", *WASH_FIELDS}
           and payload["entity_id"] == row["entity_id"] and payload["trade_date"] == day
           and _text(payload["upstream"]) and _text(payload["evidence_ref"]) and _text(payload["batch_id"])
           and parse_timestamp(day + "T15:00:00+08:00") <= parse_timestamp(payload["known_at"]) <= cutoff
           and payload["sector"] == row["sector"] and type(payload["sector_hot"]) is bool and type(payload["negative_news"]) is bool,
           "洗盘证据缺少同股、同日、板块、新闻或可知时点")
    for k in ("main_pct", "main_net_cny", "super_net_cny", "big_net_cny", "market_mean_pct"):
        _quote_number(payload[k])
    current = payload["main_net_cny"]
    if "main_inflow_cny" in features:
        _check(_number(features["main_inflow_cny"]) == current, "同日主力净入冲突")
    entries = payload["flow_history"]
    _check(isinstance(entries, list) and len(entries) in (0, 10), "吸筹需要最近十日逐日资金原件")
    flows = []
    for entry in entries:
        _check(isinstance(entry, dict) and entry.keys() == {"trade_date", "main_net_cny"}
               and date.fromisoformat(entry["trade_date"]).isoformat() == entry["trade_date"],
               "逐日资金字段错误")
        flows.append(_quote_number(entry["main_net_cny"]))
    if flows:
        stamps = [e["trade_date"] for e in entries]
        _check(all(a < b for a, b in zip(stamps, stamps[1:])) and stamps[-1] == day
               and flows[-1] == current and all(e["trade_date"] == r["trade_date"]
                    for e, r in zip(reversed(entries), reversed(history))), "逐日资金与日线或当日净入不符")
        if "main_inflow_3d_cny" in features:
            _check(sum(map(_number, flows[-3:])) == _number(features["main_inflow_3d_cny"]), "三日净入冲突")
    return [float(x) for x in flows]


def _volumes(vol, pct):
    ups = [v for v, p in zip(vol[-10:], pct[-10:]) if p > .3]
    downs = [v for v, p in zip(vol[-10:], pct[-10:]) if p < -.3]
    ratio = _avg(ups)/_avg(downs) if ups and downs else None
    change = _avg(vol[-5:])/_avg(vol[-20:])
    surge = sum(v > 3*_avg(vol[-10:]) for v in vol[-10:]) >= 2
    if ratio is not None and ratio < .9 or surge and change < 1:
        verdict = "bad"
    elif surge or change < .6:
        verdict = "warn"
    else:
        verdict = "healthy" if ratio is not None else "unknown"
    return change, ratio, min(len(ups), len(downs)), verdict


def _profile(closes, vol):
    """Volume grouped by close is an approximation, never a holding-cost estimate."""
    sample = closes[-60:]
    low, high = min(sample), max(sample)
    if high == low:
        return 0
    step = (high-low)/30
    bins = [0.] * 30
    for close, volume in zip(sample, vol[-60:]):
        bins[min(int((close-low)/step), 29)] += volume
    peak = bins.index(max(bins))
    total = sum(vol[-60:])
    centers = [_rounded(low + (i+.5)*step, 2) for i in range(30)]
    nearest = next((p for p, v in zip(centers, bins) if p > closes[-1] and v >= total*.12), None)
    if nearest is not None and _rounded((nearest/closes[-1]-1)*100, 4) <= 5:
        return -1
    return int(_rounded(bins[peak]/total*100, 1) >= 25 and closes[-1] >= centers[peak]*1.02)


def _repair_veto(history, closes, vol, low, high):
    """Only sufficient vetoes. A pass here cannot reconstruct the prior signal."""
    amounts = [_number(b.get("amount")) for b in history[-20:]]
    if None not in amounts:
        median = sum(sorted(amounts)[9:11])/2
        if median < 20_000_000 or amounts[-1] < 10_000_000:
            return "未达到原修复判据的实报成交额条件"
    if sum(_positive(b["upper_limit"]) == _positive(b["close"]) for b in history[-3:]
           if b.get("upper_limit") is not None) >= 2:
        return "近三日已有两日以上收盘涨停，须隔离极端形态"
    price = closes[-1]
    ma = _avg(closes[-20:])
    previous = _avg(closes[-25:-5])
    prior_gain = 100*(closes[-11]/closes[-31]-1)
    if price/ma > 1.2 or prior_gain > 40 or 100*(price/closes[-21]-1) > 40:
        return "上涨或均线偏离过大，超出普通趋势组"
    if (price < .99*min(low[-21:-1]) or price < ma*.97 and ma < previous
            or 100*(price/max(high[-21:-1])-1) < -15):
        return "收盘已破坏原趋势结构"
    if (100*(price/closes[-2]-1) <= -3 and vol[-1]/_avg(vol[-21:-1]) >= 1.5
            and (prior_gain >= 8 or price < ma)):
        return "放量急跌触发量价反证"
    for index in range(len(closes)-11, len(closes)-1):
        boundary = max(high[index-20:index])
        if closes[index] > boundary*1.003 and vol[index] >= 1.25*_avg(vol[index-20:index]):
            if price < boundary*.99:
                return "前期放量突破后收盘重新失守"
            break
    return None


def _momentum(closes):
    short = long = closes[0]
    signal = previous = histogram = 0.
    for price in closes[1:]:
        short = price*(2/13) + short*(1-2/13)
        long = price*(2/27) + long*(1-2/27)
        diff = short-long
        signal = diff*.2 + signal*.8
        previous, histogram = histogram, (diff-signal)*2
    return int(previous < histogram < 0) + int(short > long)


def _relay(c, high, low, vol, pct, days, turnover, market, position, cap_points, upper, finish):
    price = c[-1]
    if position is not None and position > .7 and 100*(price/max(high[-20:])-1) > -12 and sum(pct[-3:]) <= -5:
        return 0, None
    average = _avg(vol[-6:-1])
    ratio = vol[-1]/average
    above = price > _ma(c, 5) and pct[-1] > .5
    burst = above and (ratio > 1.5 or vol[-1] > average*1.4)
    recent = vol[:-1] if burst else vol
    peak = max(recent[-30:-3])
    short = _avg(recent[-3:])
    if not (.35 <= short/peak <= .65 and short < _avg(recent[-6:-3]) and turnover <= 6):
        return 0, None
    ma30 = _avg(c[-30:])
    anchor = c[:-1] if burst else c
    hold = anchor[-1] >= _ma(anchor, 20)*.98 and (burst or vol[-1] < average)
    if (not hold and anchor[-1] < ma30*.98
            or any(max(c[-3:]) < m*.95 for m in (_ma(c, 20), ma30))):
        return 0, None
    amplitudes = [(h-l)/l*100 for h, l in zip(high[-20:], low[-20:])]
    spans = [max(h-l, abs(h-p), abs(l-p)) for h, l, p in zip(high[-20:], low[-20:], c[-21:-1])]
    widths = []
    for i in range(max(20, len(c)-59), len(c)+1):
        window = c[i-20:i]
        mid = _avg(window)
        widths.append(4*sqrt(_avg([(x-mid)**2 for x in window]))/mid)
    weekly = {}
    for day, close in zip(days, c):
        weekly[date.fromisoformat(day).isocalendar()[:2]] = close
    ma10 = _ma(c, 10)
    supports = (
        _avg(amplitudes[-5:]) < .8*_avg(amplitudes),
        _avg(spans[-5:]) < .8*_avg(spans),
        sum(x < widths[-1] for x in widths)/len(widths) < .2,
        any(p <= -3 and 100*(price/cl-1) >= -p*.5 for p, cl in zip(pct[-6:-1], c[-6:-1])),
        min(c[-10:]) >= min(c[-40:-10])*.99,
        pct[-1] >= market+1,
        len(weekly) >= 10 and price >= .97*_avg(list(weekly.values())[-10:]),
        price >= ma10 >= _ma(c[:-1], 10),
    )
    score = 2 + sum(supports) + _momentum(c) + _profile(c, vol) + cap_points
    level = None
    if above and (ratio > 1.5 or vol[-1]/peak >= .5):
        strong = ratio >= (1.7 if market >= 1.5 else 2 if market <= -1 else 1.9) or vol[-1]/peak >= .6
        suspect = upper > .35 and finish < .55 or finish < .6 and pct[-1] > 3 or turnover > 15
        level = "red" if strong and price > ma10 and not suspect else "yellow"
    return score, level


def _accumulation(c, vol, pct, lower, body, position, turnover, cap_points, flow, history, volume):
    change, ratio, paired, _ = volume
    low = position is not None and position < .35
    cash = (flow["main_pct"] > Decimal("1.5") or flow["main_net_cny"] > 5_000_000
            or sum(x > 0 for x in history[-5:]) >= 3 and sum(history[-5:]) > 0)
    points = (
        low, cash, change < .75,
        -7 < sum(pct[-3:]) < 0 and _avg(vol[-3:]) < .85*_avg(vol[-6:-3]),
        paired >= 2 and ratio > 1.3,
        lower > 1.5*body and lower > .3,
        sum(history[-3:]) > 0 >= sum(history[-6:-3]),
        sum(down < -.5 and net > 0 for down, net in zip(pct[-10:], history)) >= 2,
        any(2 <= pct[i] <= 6 and vol[i] > 1.5*_avg(vol[-6:-1]) and c[i] >= _avg(c[i-4:i+1])
            for i in range(len(c)-10, len(c))),
        any(p <= -4 and 100*(c[-1]/cl-1) >= -.8*p for p, cl in zip(pct[-10:-1], c[-10:-1])),
        3 <= turnover <= 8,
    )
    narrow = any(v > 2*_avg(vol[-20:]) and abs(p) < 2 for v, p in zip(vol[-5:], pct[-5:]))
    score = sum(points) + cap_points - int(narrow) - 2*int(sum(pct[-5:]) <= -8)
    return score, low and cash and score >= 3


def wash_evidence(row, history, features, *, trade_date, as_of):
    """Caller must bind permit, upstream, batch, continuous unadjusted bars and original receipts.

    'hit' refers only to the individual evidence. Missing repair history and
    complete cross-sectional scan order prevent any projection into the pool.
    """
    result = dict(hit=None, shape=None, score=None, wash_score=None, relay_score=None,
                  accumulation_score=None, breakout=None, repair=None, reasons=[], formal=False)
    notes = result["reasons"]
    proof = features.get("wash")
    if not proof:
        notes.append("缺当时可知的洗盘资金、板块和新闻证据")
        return result
    cutoff = parse_timestamp(as_of)
    _check(cutoff.astimezone(CHINA).date().isoformat() == trade_date, "洗盘判定交易日不符")
    flows = _flow(proof, row, history, features, trade_date, cutoff)
    if row["status"] == "blocked" or proof["negative_news"] or re.search(r"^(S|\*ST)|退", row["name"], re.I):
        notes.append("原证券、新闻或日线硬风险已否决")
        return dict(result, hit=False, repair=False)
    if proof["main_net_cny"] <= 2_000_000 and proof["main_pct"] <= Decimal(".8"):
        notes.append("当日主力净额未超过 200 万元，净占比也未超过 0.8%")
        return dict(result, hit=False)
    cap = _positive(features.get("float_cap_cny"))
    turnover = _number(row.get("turnover"))
    if cap is None or turnover is None or turnover <= 0:
        notes.append("缺同口径流通市值或有效换手率")
        return result
    raw = history[-120:]
    for bar in raw:
        at = parse_timestamp(bar["as_of"]).astimezone(CHINA)
        _check(at.date().isoformat() == bar["trade_date"] and at.hour >= 15 and at <= cutoff
               and bar["entity_id"] == row["entity_id"], "洗盘输入须为同股且当时可用的已完成日线")
    bars = _bars(raw, row, trade_date, cutoff)
    if len(bars) < 30 or any(b["pct"] is None or not b["volume"] for b in bars):
        notes.append("独立洗盘核对须有最近 30 根连续、有成交及适用前收的完整日线")
        return result
    if len(bars) != len(raw) or any(a["close"] != b["prior"] for a, b in zip(bars, bars[1:])):
        notes.append("连续日线的适用前收不衔接")
        return result
    try:
        c, hi, lo, vol, pct = ([float(b[k]) for b in bars] for k in ("close", "high", "low", "volume", "pct"))
        if not all(isfinite(v) and abs(v) <= 100 for v in pct[-20:]):
            notes.append("近二十日涨跌幅超出原量能规则可用范围")
            return result
        cap_yi = _rounded(float(cap)/1e8, 1)
        cap_points = int(0 < cap_yi < 100) - int(cap_yi >= 500)
        market = _rounded(float(proof["market_mean_pct"]), 2)
        price, opening = c[-1], float(bars[-1]["open"])
        spread = hi[-1]-lo[-1]
        body = abs(price-opening)/price
        finish = (price-lo[-1])/spread if spread else 1.
        upper = (hi[-1]-max(price, opening))/spread if spread else 0.
        lower = (min(price, opening)-lo[-1])/spread if spread else 0.
        bottom, top = min(lo[-20:]), max(hi[-20:])
        pos = (price-bottom)/(top-bottom) if top > bottom else None
        volume = _volumes(vol, pct)
        change, ratio, _, quality = volume
        falling = pct[-1] < 0
        ma = _ma(c, 20)
        rising = ma > _ma(c[:-5], 20)
        supports = (sum(pct[-3:]) < 0 and change < .85, falling and bool(spread) and finish > .6,
                    price > ma and rising, proof["main_pct"] > 1,
                    falling and lower > 1.5*body and lower > .3 and lower-upper > .1,
                    quality == "healthy" and _rounded(ratio, 4) >= 1.2)
        negatives = (pct[-1] < -1 and change > 1.3, proof["main_pct"] < -1,
                     price <= ma and not rising, pos is not None and pos > .8 and abs(pct[-1]) < 1 and change > 1.2,
                     upper > 1.5*body and upper > .3 and upper-lower > .1 and pos is not None and pos > .5,
                     proof["super_net_cny"] < 0 and abs(proof["super_net_cny"]) > abs(proof["big_net_cny"]),
                     quality in ("bad", "warn"))
        wash = sum(supports) - sum(negatives)
        result["wash_score"] = wash
        notes.append(f"洗盘正证 {sum(supports)}、反证 {sum(negatives)}，净分 {wash}")
        if len(bars) < 35:
            notes.append("中继至少需 35 根，原修复判据至少需 40 根完整日线")
            return result
        days = [b["trade_date"] for b in bars]
        relay, light = _relay(c, hi, lo, vol, pct, days, float(turnover), market, pos, cap_points, upper, finish)
        result["relay_score"] = relay
        notes.append(f"中继 {relay} 分")
        if len(bars) < 40:
            notes.append("原修复判据至少需 40 根完整日线")
            return result
        veto = _repair_veto(raw, c, vol, lo, hi)
        if veto:
            notes.append(veto)
            return dict(result, hit=False, repair=False)
        if wash >= 2 or relay >= 5:
            if not proof["sector_hot"] and market > -2:
                notes.append("洗盘未通过原板块热度门槛，市场均幅也未达到恐慌日条件")
                return dict(result, hit=False)
            result.update(shape="洗盘", score=max(wash, relay), breakout=light)
        elif not flows:
            notes.append("还需十日逐日净入证据才能判定吸筹")
            return result
        else:
            score, passed = _accumulation(c, vol, pct, lower, body, pos, turnover, cap_points, proof, flows, volume)
            result["accumulation_score"] = score
            notes.append(f"吸筹 {score} 分，须同时满足低位和资金条件")
            if not passed:
                return dict(result, hit=False)
            result.update(shape="吸筹", score=score)
        if quality == "bad":
            result["score"] = max(0, result["score"]-2)
            notes.append("十日量能不利，排序分再扣 2 分")
        notes.append("仅逐股形态核对，是否入池须另核全量筛选顺序及跨日修复日志")
        return dict(result, hit=True)
    except ArithmeticError as exc:
        raise ValueError("洗盘量价数值超出原规则的计算范围") from exc
