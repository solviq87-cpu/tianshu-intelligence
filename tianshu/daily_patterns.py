"""Pure close-window calculations on one previously validated security.

Independent predicates reviewed against V6_BO @ 9afcee50a5de318aa48b6bfa10e152120ec534f1:
myrules.js, analysis.js, src/core/{radar-pattern-execution,research-pattern-candidates}.js
and the steady-up and small-candle selection sections of server.js.
Cross-sectional quant predicates: server.js 4441–48, 6224–51, 14727–54,
14808–15, 14851–59, 14910–15 and src/core/candidate-scan-coverage.js 101–116.
"""

from collections import Counter, deque
from datetime import date
from decimal import Context, Decimal, InvalidOperation, ROUND_HALF_UP, localcontext
from fractions import Fraction as F
from itertools import groupby, takewhile
from math import floor, fsum
import re

from contracts.observation import parse_timestamp
from .facts import _count, complete_traded_scope
from .market import limit_result
from .research_rules import research


def _number(x):
    if x is None:
        return None
    if type(x) not in (str, Decimal, int):
        raise ValueError("原规则输入须使用明确的十进制数值")
    try:
        d = Decimal(x)
    except InvalidOperation as exc:
        raise ValueError("原规则数值无效") from exc
    if not d.is_finite() or abs(d.as_tuple().exponent) > 256 or abs(d.adjusted()) > 256:
        raise ValueError("原规则数值超出范围")
    return F(d)


def _positive(x):
    value = _number(x)
    if value is not None and value <= 0:
        raise ValueError("市值、参考前收和价格必须为正")
    return value


def _fmt(v):
    if v is None:
        return "缺证"
    with localcontext(Context(prec=9)):
        return str(Decimal(v.numerator) / v.denominator)


def _one_decimal(v):
    return Decimal.from_float(float(v)).quantize(Decimal(".1"), context=Context(prec=300, rounding=ROUND_HALF_UP))


def _result(name, hit, *why, group="形态", **extra):
    return dict(group=group, name=name, hit=hit, reasons=list(why), **extra)


def _bars(history, row, day, cutoff, *, lot_dates=()):
    """The caller verifies continuity, calendar, licensing and bar ownership."""
    bars = []
    preceding = ""
    for record in history:
        stamp = record["trade_date"]
        if (date.fromisoformat(stamp).isoformat() != stamp or stamp > day
                or stamp <= preceding
                or record.get("entity_id", row["entity_id"]) != row["entity_id"]
                or ("as_of" in record and parse_timestamp(record["as_of"]) > cutoff)):
            raise ValueError("规则窗口重复、乱序、跨股或含未来记录")
        preceding = stamp
        item = {k: _positive(record.get(k)) for k in ("open", "high", "low", "close", "prior", "limit_pct")}
        item.update({k: _number(record.get(k)) for k in ("amount", "turnover", "volume")})
        if stamp in lot_dates and item["volume"] is None:
            item["_verified_lots"] = True
        if any(item[k] is not None and item[k] < 0 for k in ("amount", "turnover", "volume")):
            raise ValueError("规则窗口价量不符")
        if any(item[k] is None for k in ("open", "high", "low", "close")):
            # A missing bar invalidates preceding windows. Never skip the hole.
            bars.clear()
            continue
        if not item["low"] <= min(item["open"], item["close"]) <= max(item["open"], item["close"]) <= item["high"]:
            raise ValueError("规则窗口价量不符")
        item["trade_date"] = stamp
        item["action"] = record.get("action", "none")
        item["pct"] = 100 * (item["close"] / item["prior"] - 1) if item["prior"] else None
        bars.append(item)
    if bars and (bars[-1]["trade_date"] != day or bars[-1]["close"] != _positive(row["price"])
                 or bars[-1]["prior"] not in (None, _positive(row["prior"]))):
        raise ValueError("规则窗口与本次日线不一致")
    if bars:
        for field in ("turnover", "amount"):
            value = _number(row.get(field))
            if value is not None and bars[-1][field] not in (None, value):
                raise ValueError("历史最后一根与本批量额口径冲突")
    return bars


def _mean(bars, key):
    return sum(b[key] for b in bars) / len(bars)


def _high(bars):
    return max(b["high"] for b in bars)


def _low(bars):
    return min(b["low"] for b in bars)


def _all(bars, n, *fields):
    return len(bars) >= n and all(b[k] is not None for b in bars[-n:] for k in fields)


def _n_shape(bars):
    impulse, pull, end = bars[-7:-4], bars[-4:-1], bars[-1]
    x, y, z = (b["close"] for b in impulse)
    advance = 100 * (z / x - 1)
    drop = (z - min(b["close"] for b in pull)) / (z - x) if z > x else None
    peak = _high(impulse)
    ratio = end["volume"] / _mean(pull, "volume")
    ordered = x < y < z
    within = _high(pull) <= peak and _low(pull) > impulse[0]["low"]
    trigger = end["close"] > max(peak, end["open"])
    ok = (ordered and advance >= 6 and F(1, 5) <= drop <= F(13, 20)
          and within and trigger and ratio >= F(6, 5))
    return _result("N字反转", ok,
                   f"三日递升{'成立' if ordered else '不足'}，升幅 {_fmt(advance)}% ≥ 6%",
                   f"回撤 {_fmt(drop)}（0.2–0.65），区间{'有效' if within else '失守'}",
                   f"阳线突破{'成立' if trigger else '不足'}，较回撤均量 {_fmt(ratio)} 倍 ≥ 1.2")


def _box(bars):
    before = bars[-16:-1]
    top = _high(before)
    spread = 100 * (top / _low(before) - 1)
    close = bars[-1]["close"]
    return _result("箱体收盘突破", spread < 8 and close > top,
                   f"前 15 根区间 {_fmt(spread)}% < 8%，收盘 {_fmt(close)} > 前高 {_fmt(top)}")


def _duck(bars):
    def ma(n, ago):
        return _mean(bars[len(bars)-n-ago:len(bars)-ago], "close")

    def above(ago):
        return ma(5, ago) > ma(10, ago)

    age = next((a for a in range(3, 13) if above(a+1) and not above(a)), None)
    if age is None:
        return _result("老鸭头再金叉", False, "前 3–12 根未出现 5 日线下穿 10 日线")
    base, pull = bars[-age-6:-age-1], bars[-age-1:-1]
    depth = 100 * (1 - _low(pull) / _high(base))
    shrink = _mean(pull, "volume") / _mean(base, "volume")
    expand = bars[-1]["volume"] / _mean(pull, "volume")
    structural = (above(0) and all(not above(i) for i in range(1, age+1))
                  and all(min(ma(5, i), ma(10, i)) > ma(60, i) for i in range(age+2))
                  and ma(60, 0) > ma(60, 5) and bars[-1]["close"] > ma(5, 0))
    return _result("老鸭头再金叉", structural and 2 <= depth <= 15 and shrink < 1 and expand >= F(6, 5),
                   f"前 {age} 根死叉，重回多头且在上行 60 日线上方{'成立' if structural else '不足'}",
                   f"回撤 {_fmt(depth)}%（2–15%），回调量比 {_fmt(shrink)} < 1，启动量比 {_fmt(expand)} ≥ 1.2")


def _averages(bars):
    if len(bars) < 60:
        return None, None, "缺 60 根收盘"
    m5, m10, m20, m60 = (_mean(bars[-n:], "close") for n in (5, 10, 20, 60))
    short = m5, m10, m20
    spread = 100 * (max(short) / min(short) - 1)
    glue = spread < 5 and bars[-1]["close"] > max(short)
    bull = m5 > m10 > m20 > m60
    # Squared correlation with the day index equals the regression R².
    ys = [b["close"] - m20 for b in bars[-20:]]
    cross = sum(y * (2*i-19) for i, y in enumerate(ys))
    variance = sum(y*y for y in ys)
    r2 = cross**2 / (2660 * variance) if variance else None
    channel = cross > 0 and r2 is not None and r2 >= F(3, 5)
    why = (f"均线多头{'成立' if bull else '不足'}，5/10/20 日线离散 {_fmt(spread)}% < 5% "
           f"且收盘突破{'成立' if glue else '不足'}，20 日通道 R² {_fmt(r2)} ≥ 0.6、斜率须正"
           f"（{'满足' if channel else '不足'}）")
    return bull or glue or channel, glue, why


def _left_peak(bars):
    if not _all(bars, 61, "high") or not _all(bars, 2, "volume") or not bars[-2]["volume"]:
        return None, "缺前 60 根高价或两日有效成交量"
    peak = _high(bars[-61:-1])
    close = bars[-1]["close"]
    ratio = bars[-1]["volume"] / bars[-2]["volume"]
    return ratio >= F(9, 5) and close > peak, f"成交量比昨日 {_fmt(ratio)} ≥ 1.8，收盘 {_fmt(close)} > 左峰 {_fmt(peak)}"


def _near_limit(bars, tolerance):
    return [b["pct"] >= b["limit_pct"] - tolerance for b in bars]


def _strong(bars):
    if not _all(bars, 60, "pct", "limit_pct"):
        return _result("强势趋势形态", None, "缺 60 根有效日线、参考前收或限幅")
    price = bars[-1]["close"]
    m5, m10, m20 = (_mean(bars[-n:], "close") for n in (5, 10, 20))
    rising = m20 >= _mean(bars[-21:-1], "close") * F(499, 500)
    drawdown = 100 * (1 - price / _high(bars[-60:]))
    flags = _near_limit(bars[-60:], F(1, 2))
    fit = price >= m10 * F(199, 200) and (m5 > m10 or m10 > m20)
    ok = rising and fit and drawdown <= 20 and any(flags) and not all(flags[-4:])
    return _result("强势趋势形态", ok,
                   f"20 日线平升{'成立' if rising else '不足'}，贴站 10 日线且局部多头{'成立' if fit else '不足'}",
                   f"60 日回撤 {_fmt(drawdown)}% ≤ 20%，近限幅 {sum(flags)} 次须至少 1 次，"
                   f"近 4 根{'全为' if all(flags[-4:]) else '未全为'}近限幅，近似判据不证明封板")


def _auction(minutes, prior):
    if minutes is None or minutes == []:
        return (None, "缺竞价分钟证据"), (None, "缺竞价量价")
    if not isinstance(minutes, list) or len(minutes) > 11:
        raise ValueError("竞价窗口格式不符")
    early, late = [], []
    earlier = ""
    red = green = 0
    for b in minutes:
        t = b["time"]
        p, v = _positive(b["price"]), _number(b.get("volume"))
        if (not re.fullmatch(r"09:(?:1[5-9]|2[0-5])", t) or t <= earlier
                or set(b) - {"time", "price", "volume"} or p is None or v is not None and v < 0):
            raise ValueError("竞价分钟次序、价格或成交量不符")
        red += p > prior + F(1, 10**6)
        green += p < prior - F(1, 10**6)
        (early if t < "09:23" else late).append((p, v))
        earlier = t
    colors = (red > green, f"相对适用前收近似，红 {red} > 绿 {green}")
    if len(minutes) < 3 or not early or not late or any(v is None for _, v in early + late):
        return colors, (None, "前后两段竞价量价不全")
    ep, ev = map(sum, zip(*early))
    lp, lv = map(sum, zip(*late))
    if not ev:
        return colors, (None, "竞价早段成交量为零")
    rise, ratio = 100 * ((lp / len(late)) / (ep / len(early)) - 1), lv / ev
    return colors, (rise >= F(3, 10) and ratio >= F(6, 5),
                    f"09:23 起均价上移 {_fmt(rise)}% ≥ 0.3%，尾量/前量 {_fmt(ratio)} ≥ 1.2")

def _profit_info(bars, features):
    """Estimate profitable inventory from the complete, frozen 90-bar window.

    V6_BO/analysis.js 6–39, myrules.js 199–212. Compute the mass below
    today's close backwards, without constructing or updating a histogram.
    """
    value = _number(features.get("profit_pct"))
    if value is not None:
        if not 0 <= value <= 100:
            raise ValueError("获利盘须为 0–100 的百分点")
        return value, "获利盘"
    if not _all(bars, 90, "turnover"):
        return None, "获利盘"
    close = float(bars[-1]["close"])
    profitable, total = [], []
    retained = 1.0
    for b in reversed(bars[-90:]):
        if retained == 0:
            break
        turnover = min(100, max(0.1, float(b["turnover"]))) / 100
        mass = retained * turnover / 21
        retained *= 1 - turnover
        average = sum(float(b[k]) for k in ("open", "close", "high", "low")) / 4
        low, high = float(b["low"]), float(b["high"])
        width = high - low
        for tick in range(21):
            price = low + width * tick / 20
            weight = mass * (1 - abs(price - average) / max(width, 0.01))
            total.append(weight)
            # Each model price is binned to the nearest cent, ties upwards.
            cents = price * 100
            rounded = int(cents) + (cents - int(cents) >= 0.5)
            if rounded / 100 < close:
                profitable.append(weight)
    return F(fsum(profitable) / fsum(total) * 100), "90 日换手模型估计获利盘"


def _fourteen(row, bars, f, ma, left, session, profit_info):
    cap = _positive(f.get("float_cap_cny"))
    total = _positive(f.get("total_cap_cny"))
    if cap and total and cap > total:
        raise ValueError("流通市值超过总市值")
    price, prior = _positive(row["price"]), _positive(row["prior"])
    amount, seal = _number(row.get("amount")), _number(f.get("seal_amount_cny"))
    board = f.get("closing_board")
    if board is not None:
        seal, ratio = board["seal"], board["ratio"]
    else:
        ratio = seal / amount if amount and seal is not None else None
    auction = _number(f.get("auction_amount_cny"))
    if any(v is not None and v < 0 for v in (amount, seal, auction)):
        raise ValueError("原始金额不能为负")
    matched = (session.get("auction") or {}).get("matched") or {}
    streak, breaks = (_count(f.get(k)) for k in ("streak", "breaks"))
    opening = _positive(f.get("auction_price"))
    if matched:
        confirmed = _positive(matched["price"])
        if opening not in (None, confirmed):
            raise ValueError("撮合价证据冲突")
        opening = confirmed
    ticks = f.get("auction_minutes")
    colors, tail = _auction(ticks, prior)
    if opening and ticks and ticks[-1]["time"] == "09:25" and _positive(ticks[-1]["price"]) != opening:
        raise ValueError("末笔竞价与撮合价冲突")
    rules = []

    def add(name, hit, explanation):
        rules.append(_result(name, hit, explanation, group="十四条件"))

    add("流通市值", None if cap is None else 5_000_000_000 <= cap <= 10_000_000_000,
        f"流通市值 {_fmt(cap)} 元，范围 50–100 亿元"
        + (f"，总市值 {_fmt(total)} 元，50–300 亿元仅作偏好" if total else ""))
    # nextPlanUniverse (server.js 12775–79) screens membership separately
    # from the fourteen predicates. Preserve the original per-rule evidence.
    if re.search(r"^S|^\*ST|退", row["name"], re.I) or cap is not None and cap < 4_000_000_000:
        rules[0]["pool_exclusion"] = "风险简称或流通市值不足 40 亿元"
        rules[0]["reasons"].append("十四条件入池预筛排除，仍保留原分项")
    add("股价", price < 40, f"收盘 {_fmt(price)} 元 < 40 元")
    add("均线或通道", ma[0], ma[2])
    if (_all(bars, 40, "pct", "limit_pct") and _all(bars[:-1], 20, "volume")
            and _mean(bars[-21:-1], "volume") > 0):
        count = sum(_near_limit(bars[-40:], F(3, 10)))
        multiple = _mean(bars[-6:-1], "volume") / _mean(bars[-21:-1], "volume")
        add("涨停基因与堆量", count > 0 and multiple >= F(3, 2),
            f"近 40 根近似涨停 {count} 次须至少 1 次，前 5/20 日均量比 {_fmt(multiple)} ≥ 1.5")
    else:
        add("涨停基因与堆量", None, "缺 40 日适用涨跌幅及限幅或前 20 日有效成交量")
    hot, move = _count(f.get("sector_limit_count")), _number(f.get("sector_pct"))
    if move is not None and move < -100:
        raise ValueError("板块涨幅无效")
    sufficient = (hot is not None and hot >= 2) or (move is not None and move >= F(3, 2))
    observed = f.get("industry_limits")
    if f.get("sector_count_conflict"):
        add("板块效应", None, f"同日行业收盘涨停 {observed[0]} 只与原报 {hot} 只冲突，须复核")
    else:
        count = (f"行业 {observed[1]} 只中收盘涨停 {hot} 只" if observed
                 else "板块涨停数缺证" if hot is None else f"板块涨停 {hot} 只")
        change = "板块涨幅缺证" if move is None else f"板块涨幅 {_fmt(move)}%"
        add("板块效应", sufficient if sufficient or None not in (hot, move) else None,
            f"{count}（须 ≥ 2 只）或{change}（须 ≥ 1.5%）")
    if auction is not None and cap and opening:
        turn = 100 * auction / cap
        gap = 100 * (opening / prior - 1)
        add("竞价换手与涨幅", F(3, 5) <= turn <= F(3, 2) and 3 <= gap <= 6,
            f"竞价金额/流通市值 {_fmt(turn)}%（0.6–1.5%），开盘涨幅 {_fmt(gap)}%（3–6%）")
    else:
        add("竞价换手与涨幅", None, "缺撮合开盘价、竞价成交额或流通市值")
    add("竞价红绿柱", *colors)
    yesterday = bars[-2]["amount"] if len(bars) >= 2 else None
    if cap and yesterday and ratio is not None and auction is not None:
        a, b, c, d = 10000 * auction / cap, 100 * seal / cap, ratio, 100 * auction / yesterday
        add("竞流、封流、封成、竞昨", a > 200 and b > 3 and c > 1 and d > 8,
            f"竞流 {_fmt(a)}‱ > 200‱，封流 {_fmt(b)}% > 3%，封成 {_fmt(c)} > 1，竞昨 {_fmt(d)}% > 8%")
    else:
        add("竞流、封流、封成、竞昨", None, "缺竞价额、封单额、流通市值或今昨成交额")
    if None not in (streak, breaks, ratio):
        basis = "收盘封单/竞价成交" if board is not None else "封单/成交"
        add("首板封单", streak == 1 and breaks == 0 and ratio >= F(3, 10),
            f"连板 {streak} = 1，开板 {breaks} = 0，{basis} {_fmt(ratio)} ≥ 0.3")
    else:
        add("首板封单", None, "缺连板数、开板数、封单额或成交额")
    profit, label = profit_info
    if len(bars) >= 25:
        top = _high(bars[-21:-1])
        add("筹码密集突破", price > top and (profit is None or profit <= 80),
            f"收盘 {_fmt(price)} > 前 20 日高 {_fmt(top)}，"
            + ("缺获利盘，原条件仅判突破" if profit is None else f"{label} {_fmt(profit)}% ≤ 80%"))
    else:
        add("筹码密集突破", None, "缺 25 根日线及前 20 日高点")
    add("排除四连板及以上", None if streak is None else streak < 4,
        f"盘后连板 {_fmt(streak)} 须低于 4，超限直接否决")
    whale = f.get("whale")
    net = _number(f.get("whale_net_cny" if whale is True else "lhb_net_cny"))
    if type(whale) is bool and net is not None and (not whale or net > 0):
        add("大游资介入", whale, f"已核榜单席位{'符合' if whale else '未达'}，净买 {_fmt(net)} 元")
    else:
        add("大游资介入", None, "缺可知龙虎榜席位判断或对应净买额")
    add("倍量过左峰", *left)
    add("竞价尾段抢筹", *tail)
    return rules


def _kd_series(c, low, high):
    """Shared nine-bar oscillator for the original trend and shape rules."""
    k = d = 50.0
    for i in range(8, len(c)):
        floor, top = min(low[i-8:i+1]), max(high[i-8:i+1])
        if top > floor:
            k = (2/3)*k + (1/3)*((c[i]-floor)/(top-floor)*100)
            d = (2/3)*d + (1/3)*k
            yield k, d


def _trend_score(bars, channel, m5, m20, drawdown, small, steady):
    """Rank valid trend candidates only. V6_BO analysis.js 709–789, 1222–69, 1311–41."""
    c, low, high = ([float(b[k]) for b in bars] for k in ("close", "low", "high"))
    price = bars[-1]["close"]
    m60 = _mean(bars[-60:], "close")
    recent = list(deque(_kd_series(c, low, high), maxlen=5))
    kd = 0
    if recent:
        k, d = recent[-1]
        change = -4 if k <= d else 0
        for (pk, pd), (ck, cd) in reversed(list(zip(recent, recent[1:]))):
            if pk <= pd and ck > cd or pk >= pd and ck < cd:
                change = 6 if ck > cd else -6
                break
        kd = change - 8 * (_one_decimal(k) >= 85)
    volume = 0
    if _all(bars, 20, "volume") and _mean(bars[-20:], "volume") > 0:
        bar = bars[-1]
        ratio = bar["volume"] / _mean(bars[-20:], "volume")
        upper = 1 - max(price, bar["open"]) / bar["high"]
        lift = m5 > _mean(bars[-10:-5], "close") * F(201, 200)
        if ratio >= F(3, 2) and upper >= F(1, 50) and price < bar["high"] * F(199, 200):
            volume = -4
        elif lift and ratio >= F(13, 10) and price >= (bar["high"] + bar["low"]) / 2:
            volume = 6
        elif lift and ratio < F(9, 10):
            volume = 4
    move = 100 * (price / bars[-21]["close"] - 1)
    # Every successful channel has positive flow and stands above the 20-day average.
    points = (30 + 7 + 8 + (10 if price > m60 else -10) + 12 * (m5 > m20 > m60)
              + min(15, max(-12, move * F(2, 3))) + max(-6, (25-drawdown) * F(4, 5))
              + 8 * (price >= _high(bars[-20:]) * F(199, 200))
              + (10 if steady else 6 if small else 0) + {"强势": 14, "V反": 10}.get(channel, 0))
    return dict(trend_score=max(0, min(100, floor(points + kd + volume + F(1, 2)))),
                kdj_points=kd, volume_points=volume, channel=channel)


def _trends(row, bars, f, strong):
    cap = _positive(f.get("float_cap_cny"))
    names = ("趋势轨道", "稳态上行", "小阳线")
    if not cap or len(bars) < 25 or not _all(bars, 20, "pct"):
        return [_result(n, None, "缺 25 根日线、近 20 日适用前收或流通市值", group="趋势") for n in names]
    pct = [b["pct"] for b in bars[-20:]]
    last = bars[-1]
    price = last["close"]
    m20 = _mean(bars[-20:], "close")
    rising = m20 >= _mean(bars[-21:-1], "close") * F(499, 500)
    amp = _one_decimal(sum(100 * (b["high"] - b["low"]) / a["close"]
                           for a, b in zip(bars[-21:-1], bars[-20:])) / 20)
    swings = sum(abs(v) >= 5 for v in pct)
    calm = amp <= Decimal("5.5") and swings < 4 and not (max(pct) >= 7 and min(pct) <= -7)
    cap_yi = _one_decimal(cap / 100_000_000)
    enough = cap_yi >= 50
    junk = bool(re.search(r"^S|^\*ST|退", row["name"], re.I))
    restricted = (junk or "N" in row["name"] or "C " in row["name"]
                  or row["entity_id"][-6:].startswith(("30", "68")))
    base = f"原趋势规则流通市值 {cap_yi} 亿元须满 50 亿，20 日均振幅 {amp}%，大幅波动 {swings} 天"
    two_days = row.get("turnover") is not None and bars[-2]["turnover"] is not None

    def result(name, hit, why, **extra):
        return _result(name, hit, base, why, group="趋势", **extra)

    small = sum(0 < p <= 5 for p in pct[-8:])
    longest = max((len(list(group)) for up, group in groupby(pct[-8:], lambda p: p > 0) if up), default=0)
    summed = _one_decimal(sum(pct[-8:]))
    bank = "银行" in row["sector"] or "银行" in row["name"]
    mild = small >= 5 and min(pct[-8:]) >= -3 and max(pct[-8:]) <= 6 and 2 <= summed <= 15
    consecutive = mild and longest >= 4
    m5 = _mean(bars[-5:], "close")
    gentle = (m5 > _mean(bars[-6:-1], "close") * F(1001, 1000)
              and abs(price - m5) <= m5 * F(3, 100)
              and all(-6 <= b["pct"] <= 7 and abs(b["close"] - m5) <= m5 * F(6, 100)
                      for b in bars[-5:]))
    # The volatility check depends on the channel even when flow is unknown.
    drawdown = 100 * (1 - price / _high(bars[-60:]))
    channel = "温和" if gentle else "强势" if strong["hit"] else None
    pending = channel is None and (strong["hit"] is None or not _all(bars, 6, "amount"))
    if not channel and not pending:
        avg = _mean(bars[-6:-1], "amount")
        if (5 <= pct[-1] < last["limit_pct"] * F(19, 20) and price > m20
                and last["low"] <= _low(bars[-6:-1]) * F(51, 50) and drawdown <= 40
                and 0 < avg * F(3, 2) <= last["amount"]
                and last["open"] <= bars[-2]["close"] * F(51, 50)
                and not all(_near_limit(bars[-4:], F(1, 2)))):
            channel = "V反"
    strong_stable = min(pct) > -7
    stable = strong_stable if channel in ("强势", "V反") else calm
    soft = enough and not bank and consecutive and stable
    if pending and enough and not bank and consecutive and strong_stable != calm:
        soft = None
    candle = result("小阳线", soft if two_days else None,
                    f"近 8 根小阳 {small} ≥ 5，最长连涨 {longest} ≥ 4，涨幅之和 {summed}%（2–15%），"
                    f"单日须在 −3% 至 6%，{'银行排除' if bank else '非银行'}"
                    + ("" if two_days else "，缺两日换手"), run_length=longest, cap_yi=str(cap_yi))

    run = len(list(takewhile(lambda i: bars[-i]["close"] > bars[-i-1]["close"], range(1, len(bars)))))
    cumulative = _one_decimal(100 * (price / bars[-run-1]["close"] - 1))
    if last["limit_pct"] is None or not _all(bars, run, "pct"):
        steady = result("稳态上行", None, "缺本日限幅或连续收涨区间适用前收")
    else:
        ok = (enough and calm and price >= 2 and pct[-1] < last["limit_pct"] - F(1, 2)
              and run >= 3 and all(0 < b["pct"] <= 7 for b in bars[-run:])
              and 2 <= cumulative <= 25 and price > m20 and rising)
        steady = result("稳态上行", ok,
                        f"连涨 {run} ≥ 3 根，单日须为正且 ≤ 7%，累计 {cumulative}%（2–25%），"
                        f"站上平升 20 日线{'成立' if price > m20 and rising else '不足'}，"
                        "收盘须满 2 元且远离涨停", run_length=run)

    three_day = _number(f.get("main_inflow_3d_cny"))
    flow = three_day if three_day is not None else _number(f.get("main_inflow_cny"))
    if f.get("scan_funds_missing"):
        trend = result("趋势轨道", None, "三日净额、对应成交额或原始扫描名册未齐，不能用汇总代替")
    elif not two_days or flow is None or len(bars) < 60:
        trend = result("趋势轨道", None, "缺两日换手、主力净额或 60 根日线")
    elif pending:
        trend = result("趋势轨道", None, "缺强势通道证据或 V 反所需成交额")
    elif not _all(bars, 20, "volume"):
        trend = result("趋势轨道", None, "缺近 20 日成交量，无法核实量价评分")
    elif _mean(bars[-20:], "volume") == 0:
        trend = result("趋势轨道", None, "近 20 日均量为零，量比未定义，无法核实量价评分")
    else:
        medium = channel == "V反" or price > m20 and rising and drawdown <= 25
        trend = result("趋势轨道", bool(channel and enough and stable and medium and flow > 0),
                       f"{channel or '无适用'}通道，{'三日' if three_day is not None else '当日'}主力净额 {_fmt(flow)} 元，须为正，"
                       f"60 日回撤 {_fmt(drawdown)}%，中期{'通过' if medium else '不符'}，"
                       f"波动{'通过' if stable else '超限'}")
    if junk:
        steady = result("稳态上行", False, "风险简称排除")
    if restricted:
        trend, candle = (result(name, False, "原预筛排除该板块或简称") for name in ("趋势轨道", "小阳线"))
    if trend["hit"]:
        tie = 0 if three_day is None else int(three_day/10000 + F(1, 2))
        trend.update(_trend_score(bars, channel, m5, m20, drawdown, mild, consecutive), flow_rank=tie)
        trend["reasons"].append(f"趋势分 {trend['trend_score']}，KDJ {trend['kdj_points']:+}，量价 {trend['volume_points']:+}")
    for rule in (trend, candle):
        if rule["hit"]:
            rule["two_day_turnover"] = str((_number(row["turnover"])+bars[-2]["turnover"])/2)
    return [trend, steady, candle]


def _price_streak(history):
    """Count exact closes at verified limit prices. A missing boundary is not a reset."""
    streak = 0
    for record in reversed(history):
        state = limit_result(record)
        if state is None:
            return None
        if state != "收盘涨停":
            return streak
        if _positive(record["high"]) != _positive(record["close"]):
            return None
        streak += 1
    return None


def analyze_patterns(row, history, features, *, as_of, trade_date, session_row=None, ranks=None,
                     main_inflows=None, shanghai_closes=None, industry_counts=None, lot_dates=()):
    """Once per frozen daily row. No delivery, qualification or score changes."""
    cutoff = parse_timestamp(as_of) if isinstance(as_of, str) else as_of
    f = features or {}
    if session_row and (session_row["entity_id"] != row["entity_id"]
                        or _positive(session_row["prior"]) != _positive(row["prior"])
                        or session_row["name"] != row["name"] or session_row["sector"] != row["sector"]):
        raise ValueError("竞价接力证据证券不符")
    if not isinstance(f.get("research", []), list):
        raise ValueError("研究分项须为数组")
    for packet in f.get("research", []):
        proof = packet.get("payload") if isinstance(packet, dict) else None
        if not isinstance(proof, dict):
            raise ValueError("附加研究材料缺少逐项证据")
        streak = f.get("streak")
        if (streak is not None and (proof.get("field") == "limit_streak" and proof.get("value") != streak
                or proof.get("field") == "sealed_at_close" and proof.get("value") is not (streak > 0))):
            raise ValueError("研究连板、收盘封板与原始依据冲突")
    bars = _bars(history or [], row, trade_date, cutoff, lot_dates=lot_dates)
    ma, left = _averages(bars), _left_peak(bars)
    profit_info = _profit_info(bars, f)
    rules = _fourteen(row, bars, f, ma, left, session_row or {}, profit_info)
    # Each unadjusted shape requires its own uninterrupted window. A
    # distribution can change the basis even if the quoted prior rounds back.
    def shape(n, name, evaluate):
        window = bars[-n:]
        if len(window) < n or not all(b["volume"] and b["prior"] for b in window):
            return _result(name, None, f"缺 {n} 根有效价量及前收")
        if any(b["action"] != "none" for b in window):
            return _result(name, None, f"近 {n} 根含权益变动，暂停跨口径形态比较")
        return evaluate(window)

    strong = shape(60, "强势趋势形态", _strong)
    patterns = [shape(7, "N字反转", _n_shape), shape(16, "箱体收盘突破", _box),
                shape(80, "老鸭头再金叉", _duck),
                shape(60, "均线粘合突破", lambda _: _result("均线粘合突破", *ma[1:])),
                shape(61, "倍量过左峰", lambda _: _result("倍量过左峰", *left)), strong]
    trends = _trends(row, bars, f, strong)
    assessments = research(row, bars, f.get("research", []), trade_date, cutoff,
                           frames=(session_row or {}).get("_research_frames"),
                           price_streak=_price_streak(history) if len(bars) >= 27 else None,
                           closing_board=f.get("closing_board"),
                           raw_ratio=f.get("observed_volume_ratio"), industry_counts=industry_counts,
                           main_inflows=main_inflows, shanghai_closes=shanghai_closes)
    return rules + patterns + trends + assessments + _quant(row, bars, f, profit_info, ranks)


class QuantRanks:
    """Keep only the observations and pending predicates needed before freezing."""

    def __init__(self):
        self.rates = {}
        self.turnover = {}
        self.sectors = {}

    def finish(self, run, relay):
        rows = run["rows"]
        if not complete_traded_scope(run):
            return
        # Two-day turnover ranks require a rate for the entire universe.
        # A non-trading day cannot stand in for a reported zero turnover.
        if self.turnover and not run.get("excluded") and self.rates.keys() == {row["entity_id"] for row in rows}:
            ordered = sorted(self.rates.values(), reverse=True)
            boundary = ordered[min(100, len(ordered)) - 1]
            tied = len(ordered) > 100 and boundary == ordered[100]
            for key, rule in self.turnover.items():
                value = self.rates[key]
                if tied and value == boundary:
                    rule["reasons"][-1] = "第 100 名与榜外换手并列，缺原始先后顺序"
                    continue
                rule["hit"] = value >= boundary
                rule["reasons"][-1] = (f"两日平均换手 {value:g}%，全市场 {len(ordered)} 只，"
                                       f"前百门槛 {boundary:g}%")
        if not self.sectors or not relay or "boards" not in relay:
            return
        boards = relay["boards"]
        # The source group and the industry may use different classifications.
        aligned = all(b["group"] == b["sector"] for b in boards.values())
        counts = Counter(b["sector"] for b in boards.values())
        context = run.get("context") or {}
        sizes = Counter(r["sector"] for r in rows)
        close = parse_timestamp(run["trade_date"] + "T15:00:00+08:00")
        for key, (sector, reported, rule) in self.sectors.items():
            if key not in boards and not (context.get("sector_sizes", {}).get(sector) == sizes[sector]
                    and context.get("membership_at") and parse_timestamp(context["membership_at"]) <= close):
                continue
            count = counts[sector]
            if reported is not None and count != reported:
                rule["hit"] = None
                rule["reasons"][-1] = "同板涨停数与已核收盘封板名单冲突"
                continue
            if not aligned or not relay["leaders"]:
                continue
            hot = sector in relay["leaders"]
            rule["hit"] = hot and count >= 1
            rule["reasons"][-1] = f"{sector}同板涨停 {count} 只，{'进入' if hot else '未入'}当日主线前五"


def _quant(row, bars, f, profit_info, ranks):
    """Single quantPicksScan predicate set for both candidate and complete views."""
    cap = _positive(f.get("float_cap_cny"))
    today = _positive(row["price"])
    pct = 100 * (today / _positive(row["prior"]) - 1)
    turn = _number(row.get("turnover"))
    rules = []
    key = row["entity_id"]
    # Rank the entire observed universe before any name or capital exclusions.
    if ranks is not None and len(bars) >= 5 and turn is not None and bars[-2]["turnover"] is not None:
        ranks.rates[key] = (float(turn) + float(bars[-2]["turnover"])) / 2

    excluded = cap is not None and (cap < 4_000_000_000 or re.search(r"^S|^\*ST|退", row["name"], re.I))

    def add(title, hit, reason):
        if cap is None:
            reason, hit = "缺流通市值，无法核实 40 亿硬门", None
        elif excluded:
            reason, hit = f"风险简称或流通市值 {_fmt(cap)} 元未过 40 亿硬门", False
        rules.append(_result(title, hit, reason, group="量化"))
        return rules[-1] if cap and not excluded else None

    profit, label = profit_info
    if _all(bars, 90, "pct", "limit_pct") and profit is not None:
        count = sum(_near_limit(bars[-90:], F(3, 10)))
        prerequisite = (all(b["pct"] > 0 for b in bars[-3:]) and 0 < pct <= 7 and profit >= 70 and count >= 2)
        rule = add("三连阳换手前百", None if prerequisite else False,
                   f"三连涨且当日涨幅 {_fmt(pct)}% ≤ 7%，{label} {_fmt(profit)}% ≥ 70%，"
                   f"90 日近涨停 {count} ≥ 2 次，连续同股日线已覆盖上市 30 日")
        if prerequisite and rule:
            rule["reasons"].append("缺全市场完整两日换手排名")
            if ranks is not None:
                ranks.turnover[key] = rule
    else:
        add("三连阳换手前百", None, "缺 90 日涨停窗口、获利盘、上市天数或全市场两日换手排名")
    if len(bars) >= 5 and _all(bars, 2, "volume"):
        m5 = _mean(bars[-5:], "close")
        shrink = bars[-1]["volume"] < bars[-2]["volume"]
        add("缩量守五日线", pct > 0 and shrink and today >= F(199, 200) * m5,
            f"涨幅 {_fmt(pct)}% > 0，{'缩量' if shrink else '未缩量'}，收盘 {_fmt(today)} ≥ 五日线 {_fmt(m5)} × 0.995")
    else:
        add("缩量守五日线", None, "缺五日均线或两日成交量")
    if turn is not None and _all(bars[:-1], 5, "turnover") and all(b["turnover"] > 0 for b in bars[-6:-1]):
        avg = sum(float(b["turnover"]) for b in bars[-6:-1]) / 5
        multiple = Decimal.from_float(float(turn) / avg).quantize(
            Decimal(".01"), context=Context(prec=600, rounding=ROUND_HALF_UP))
        detail = f"涨幅 {_fmt(pct)}%，换手 {_fmt(turn)}%，较前五日均值 {multiple} 倍"
        add("换手承接区间", F(31, 10) < pct < 7 and F(9, 2) < turn < 10
            and Decimal(".7") <= multiple <= Decimal("1.92"),
            detail + "，分别要求 (3.1,7)、(4.5,10)、[0.7,1.92]")
        add("换手加速", 3 < pct <= 5 and 5 < turn <= 10 and multiple > Decimal("1.4"),
            detail + "，分别要求 (3,5]、(5,10]、> 1.4")
    else:
        for name in ("换手承接区间", "换手加速"):
            add(name, None, "缺本日及前五日有效换手率")
    if cap and turn is not None and len(bars) >= 60 and _all(bars, 6, "volume"):
        expanding = _mean(bars[-3:], "volume") > _mean(bars[-6:-3], "volume")
        m60 = _mean(bars[-60:], "close")
        candidate = (cap < 50_000_000_000 and turn > 3 and today > F(5, 2)
                     and today >= F(199, 200) * m60 and expanding)
        reported = _count(f.get("sector_limit_count"))
        conflict = f.get("sector_count_conflict")
        rule = add("板块放量守六十日线", None if candidate and (conflict or reported != 0) else False,
                   f"市值 {_fmt(cap)} 元须低于 500 亿，换手 {_fmt(turn)}% > 3%，收盘须高于 2.5 元并守住"
                   f"六十日线 {_fmt(m60)} × 0.995，近三日量{'增' if expanding else '未增'}")
        if candidate and rule and conflict:
            rule["reasons"].append("同板涨停数与同日行业收盘原件冲突")
        elif candidate and rule:
            rule["reasons"].append("同板涨停 0 只，至少 1 只" if reported == 0 else "缺同板涨停或原主线热度前五依据")
            if ranks is not None:
                ranks.sectors[key] = (row["sector"], reported, rule)
    else:
        add("板块放量守六十日线", None, "缺六十日线、六日成交量、换手或原主线热度排名")
    add(*_volume_breakout(bars, today))
    if not excluded and cap and any(r["hit"] is not False for r in rules):
        # Only compare a contiguous unadjusted history with its own last close.
        # This adjustment is applied after the two cross-sectional predicates settle.
        from .volume_profile import _profile, _volumes
        part = bars[-60:]
        if len(part) >= 30 and all(b["volume"] for b in part) and _all(part, 20, "pct"):
            volumes = [float(b["volume"]) for b in part]
            profile = _profile([float(b["close"]) for b in part], volumes)
            health = _volumes(volumes, [float(b["pct"]) for b in part[-20:]])[-1]
            rules[0]["score_adjustments"] = dict(profile=2 * profile,
                                                 volume={"bad": -4, "warn": -2}.get(health, 0))
    return rules


def _volume_breakout(bars, today):
    if len(bars) >= 21 and _all(bars, 6, "volume") and _mean(bars[-6:-1], "volume") > 0:
        a, b, c = (_mean(bars[-n:], "close") for n in (5, 10, 20))
        top = _high(bars[-21:-1])
        ratio = bars[-1]["volume"] / _mean(bars[-6:-1], "volume")
        return ("放量突破二十日高", a > b > c and today >= top and ratio > F(13, 10),
            f"均线 {_fmt(a)} > {_fmt(b)} > {_fmt(c)}，收盘 {_fmt(today)} ≥ 前高 {_fmt(top)}，"
            f"成交量较前五日均值 {_fmt(ratio)} > 1.3 倍")
    else:
        return ("放量突破二十日高", None, "缺 21 根日线或前五日有效均量")
