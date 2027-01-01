"""Independent observations on the already authorized close. No ranking or signals.

Behavioral references (9afcee50, src): core/shortline/{pattern-evidence:329–341,
stock-risk-evidence:612–631,706–716, index-evidence:57, derived-factor-observations:133–196};
strategy/{linked-factor-research:68–110, signal-confirmation-research:13–65,
quality-volume-reversal-research:19–134, open-source-research-signals:22–111,
repair-pattern-research:320–391}. See docs/research-reuse.md.
"""
from fractions import Fraction as F
from math import expm1, fsum, log, log1p, sqrt
import re

from .daily_patterns import _bars, _fmt
from .strategy import observed_volume_ratio


def _fact(key, label, result=None, note="缺少同口径连续收盘量价"):
    return dict(key=key, name=label, result=result, note=note)


def _relative(seq):
    return seq[-1] * (len(seq)-1) / sum(seq[:-1])


def _center(values):
    mean = fsum(values) / len(values)
    centered = [v - mean for v in values]
    return centered, fsum(v*v for v in centered)


def _dot(x, y):
    return fsum(a*b for a, b in zip(x, y))


def _rsv(seq):
    low = min(b["low"] for b in seq)
    high = max(b["high"] for b in seq)
    return 100*(seq[-1]["close"]-low)/(high-low) if high > low else None


def _quality(bars, prices, volumes):
    last = prices[-1]
    prior = sum(prices[-21:-1])/20
    changes = [p/q-1 for p, q in zip(prices[-20:], prices[-21:-1])]
    rising = sum(r > 0 for r in changes)
    y, yy = _center([log(p) for p in prices[-20:]])
    x, xx = _center(range(20))
    xy = _dot(x, y)
    slope = 100*expm1(xy/xx)
    r2 = min(1., xy*xy/(xx*yy)) if yy > 1e-15 else None
    quality = None if r2 is None else r2 >= .7 and slope >= .15 and last > prior and rising >= 12
    yield _fact("linear", "对数趋势质量", quality,
                f"20日 R² {round(r2, 6) if r2 is not None else '波动不足'}，日斜率 {slope:.4f}%，"
                f"上涨日占比 {5*rising}%，前20日均价 {_fmt(prior)}")

    signed = [(int(r > 0)-int(r < 0))*v for r, v in zip(changes, volumes[-20:])]
    ratio = 100*sum(signed)/sum(volumes[-20:])
    short = sum(signed[-5:])
    gain = 100*(last/prices[-21]-1)
    yield _fact("signed", "方向成交量累积", ratio >= 20 and short > 0 and -5 <= gain <= 12 and last > prior,
                f"20日净占比 {_fmt(ratio)}%，近5日净股数 {short}，20日涨幅 {_fmt(gain)}%。不代表资金净流入")
    # Scale before float conversion so an extreme ratio cannot overflow the archive.
    scale = max(F(1), max(map(abs, changes)))
    x, xx = _center([float(v/scale) for v in changes])
    y, yy = _center([log1p(v) for v in volumes[-20:]])
    corr = None
    if xx/20 > 1e-15*float(1/scale**2) and yy/20 > 1e-15:
        corr = min(1., max(-1., _dot(x, y)/sqrt(xx*yy)))
    yield _fact("corr", "20日收益与对数成交量", None if corr is None else f"{corr:.6f}",
                "收益或成交量波动不足" if corr is None else "成交股数取 log(1+股数)，与量变相关分列")
    before, now = _rsv(bars[-15:-1]), _rsv(bars[-14:])
    mult = _relative(volumes[-21:])
    reversal = None if None in (before, now) else (
        before <= 30 and now >= 45 and last > prices[-2] and mult >= F(11, 10))
    yield _fact("rsv", "区间低位反转", reversal,
                f"14日 RSV {_fmt(before)}% → {_fmt(now)}%，相对前20日均量 {_fmt(mult)} 倍")


def _confirm(bars, prices):
    # Latest occurrence wins ties at either extreme of the last 26 sessions.
    recent = bars[-26:]
    top = max((b["high"], i) for i, b in enumerate(recent))[1]
    bottom = max((-b["low"], i) for i, b in enumerate(recent))[1]
    current, previous = sum(prices[-30:])/30, sum(prices[-31:-1])/30
    cross = sum(prices[-16:-1])/15 <= previous and sum(prices[-15:])/15 > current
    yield _fact("aroon", "均线交叉与趋势确认", cross and top > bottom,
                f"15日线上穿30日线{'成立' if cross else '未成立'}，Aroon25 为 {4*(top-bottom)}")
    # Use unrounded values for the crossover. The published MACD fields
    # are rounded to four places and cannot determine a near-zero crossing.
    fast = slow = float(prices[0])
    signal = hist = 0.
    for price in map(float, prices[1:]):
        fast = 2*price/13 + (1-2/13)*fast
        slow = 2*price/27 + (1-2/27)*slow
        diff = fast-slow
        signal = 2*diff/10 + (1-2/10)*signal
        prior, hist = hist, diff-signal
    yield _fact("macd30", "MACD 与上行均线", prior <= 0 < hist and prices[-1] > current > previous,
                f"DIF−DEA {prior:.6g} → {hist:.6g}，30日均线 {_fmt(previous)} → {_fmt(current)}")


def _wilder(values, period):
    level = sum(values[:period])/period
    for value in values[period:]:
        level += (value-level)/period
    return level


def _volatility(bars, prices, volumes):
    # Two pre-existing daily research definitions. No library defaults or
    # intraday futures assumptions. First observation seeds the prior close.
    ranges = [max(b["high"], p)-min(b["low"], p) for b, p in zip(bars[1:], prices)]
    last = prices[-1]
    atr14, atr22 = (100*_wilder(ranges, n)/last for n in (14, 22))
    typical = [(b["high"]+b["low"]+b["close"])/3 for b in bars[-14:]]
    center = sum(typical)/14
    deviation = sum(abs(p-center) for p in typical)/14
    cci = (typical[-1]-center)/(F(15, 1000)*deviation) if deviation else None
    prior = sum(prices[-21:-1])/20
    variance = sum((p-prior)**2 for p in prices[-21:-1])/20
    mult = _relative(volumes[-21:])
    above = last > prior and (last-prior)**2 > 4*variance
    result = None if cci is None else above and cci > 100 and 1 <= atr14 <= 9 and mult >= F(6, 5)
    yield _fact("band", "布林突破与波动核对", result,
                f"前20日上轨{'已越过' if above else '未越过'}，CCI14 {_fmt(cci)}，ATR14 占收盘 {_fmt(atr14)}%，量倍数 {_fmt(mult)}")

    def rsi(changes):
        gains = _wilder([max(F(0), c) for c in changes], 5)
        total = _wilder([abs(c) for c in changes], 5)
        return 100*gains/total if total else None

    changes = [p-q for p, q in zip(prices[1:], prices)]
    before, now = rsi(changes[:-1]), rsi(changes)
    result = None if None in (before, now) else before <= 55 < now and last > prior and 1 <= atr22 <= 9
    yield _fact("recovery", "RSI 恢复与波动核对", result,
                f"Wilder RSI5 {_fmt(before)} → {_fmt(now)}，ATR22 占收盘 {_fmt(atr22)}%，前20日均价 {_fmt(prior)}")


def _setup(bars, prices, volumes):
    # Component observations only. A frozen prior plan, event safety and
    # execution constraints cannot be reconstructed from today’s candles.
    recent, earlier = bars[-6:-1], bars[-16:-6]
    def amplitude(seq):
        return sum((b["high"]-b["low"])/b["close"] for b in seq)/len(seq)
    base = amplitude(earlier)
    narrow = amplitude(recent)/base if base else None
    shrink = 3*sum(volumes[-6:-1])/sum(volumes[-21:-6])
    yield _fact("compress", "确认日前量幅收缩",
                None if narrow is None else narrow <= F(3, 4) and shrink <= F(85, 100),
                f"前5日均振幅相对此前10日 {_fmt(narrow)} 倍，均量相对此前15日 {_fmt(shrink)} 倍")
    peak, index = max((b["high"], i) for i, b in enumerate(bars[-21:-1]))
    age = 20-index
    retreat = 100*(min(prices[-6:-1])/peak-1)
    advance = 100*(prices[-11]/prices[-31]-1)
    rising = sum(prices[-20:]) >= sum(prices[-25:-5])
    support = min(b["low"] for b in bars[-3:]) >= F(995, 1000)*min(b["low"] for b in bars[-8:-3])
    setup = (advance >= 6 and -15 <= retreat <= -3 and 3 <= age <= 15 and rising
             and prices[-1] >= F(97, 100)*sum(prices[-20:])/20 and support)
    yield _fact("pullback", "上升后回踩与低点支撑", setup,
                f"前置20日涨幅 {_fmt(advance)}%，距前高 {age} 根，确认前回撤 {_fmt(retreat)}%，均线与低点另核")
    today = bars[-1]
    threshold = max(sum(prices[-10:])/10, max(b["high"] for b in bars[-4:-1]))*F(1003, 1000)
    strong = (today["high"] > today["low"] and
              prices[-1]-today["low"] >= F(65, 100)*(today["high"]-today["low"]))
    mult = _relative(volumes[-21:])
    yield _fact("reclaim", "同日价量确认条件",
                prices[-1] > max(threshold, prices[-2]) and strong and mult >= F(5, 4),
                f"收盘须高于 {_fmt(threshold)} 且上涨，位于日内上部35%，量为前20日均量 {_fmt(mult)} 倍。仅核条件")


def _daily(bars):
    prices = [b["close"] for b in bars]
    volumes = [b["volume"] for b in bars]
    if len(bars) >= 21:
        past = bars[-21:-1]
        high = max(b["high"] for b in past)
        low = min(b["low"] for b in past)
        spread = high-low
        if 0 < spread <= low*F(12, 100):
            floor = any(low*F(985, 1000) <= b["low"] <= low+spread*F(15, 100)
                        and b["close"] >= low+spread*F(3, 10) for b in bars[-21:])
            ceiling = any(b["high"] >= high-spread*F(15, 100)
                          and b["close"] <= high-spread*F(3, 10) for b in past)
            mult = observed_volume_ratio(bars)
            yield _fact("28:1", "箱底企稳", floor, f"前20日箱底 {_fmt(low)}，含当日核对")
            yield _fact("28:2", "箱顶回落", ceiling, f"前20日箱顶 {_fmt(high)}，不含当日")
            yield _fact("28:3", "放量越过箱顶", prices[-1] > high and mult >= F(13, 10),
                        f"收盘 {_fmt(prices[-1])}，前5日均量的 {_fmt(mult)} 倍")
    if len(bars) >= 31:
        yield from _volatility(bars, prices, volumes)
        for n, threshold, label in ((20, 14, "通道放量突破"), (10, 13, "窄幅放量启动")):
            past = bars[-n-1:-1]
            high = max(b["high"] for b in past)
            low = min(b["low"] for b in past)
            width = 100*(high/low-1)
            mult = _relative(volumes[-n-1:])
            yield _fact(f"break{n}", label,
                        prices[-1] > high and mult >= F(threshold, 10) and (n == 20 or width <= 8),
                        f"前{n}日最高 {_fmt(high)}，振幅 {_fmt(width)}%，今日量为前期均量 {_fmt(mult)} 倍")
    if len(bars) >= 40:
        yield from _confirm(bars, prices)
        yield from _setup(bars, prices, volumes)
    if len(bars) >= 45:
        yield from _quality(bars, prices, volumes)


def auction_evidence(rows, evidence, readings, industries):
    """Use only a verified match, never a daily open or indicative quote alone."""
    matches, groups = {}, {}
    for row in rows:
        key, sector = row["entity_id"], row["sector"]
        daily = row.get("bar", {})
        packet = evidence[key].get("pattern_inputs", {})
        payload = packet.get("payload", {})
        price = payload.get("values", {}).get("auction_price")
        live = readings.get(key, {})
        frame = live.get("_research_frames", {}).get("matched")
        if live and (live.get("status") == "冲突" or live.get("name") != row["name"]
                     or live.get("sector") != sector or not live.get("prior")
                     or F(live["prior"]) != F(row["prior"])):
            continue
        if price is not None:
            source = ("close", packet["source"], payload["upstream"])
        elif frame:
            price = frame["price"]
            source = ("session", frame["at"], live["auction"]["matched"]["source"])
        else:
            continue
        if (not daily.get("open") or F(daily["open"]) != F(price)
                or frame and F(frame["price"]) != F(price)):
            continue
        matches[key] = F(price)
        groups.setdefault(sector, []).append((source, F(price) > F(row["prior"])))
    breadth = {}
    for sector, entries in groups.items():
        if sector not in industries:
            continue
        size = industries[sector][0][1]
        if size >= 2 and len(entries) == size and len({e[0] for e in entries}) == 1:
            breadth[sector] = sum(e[1] for e in entries), size
    return matches, breadth


def _opening(row, matches, breadth):
    # recognize.mjs 77,116. Neither measure is order-book dispersion.
    if row["sector"] in breadth:
        up, count = breadth[row["sector"]]
        yield _fact("36:4", "同行业竞价上涨占比", 5*up >= 3*count,
                    f"完整名册实报撮合高于前收 {up}/{count}，核对下限60%。仅供盘后复核")
    match = matches.get(row["entity_id"])
    if not match:
        return
    prior = F(row["prior"])
    gap = 100*(match/prior-1)
    yield _fact("36:0", "竞价小幅高开", 0 < gap <= 3, f"实报撮合涨幅 {_fmt(gap)}%，高于0且不超过3%")
    tape = row.get("minutes", {}).get("bars", [])
    if len(tape) < 15 or any(b["end"][11:16] != f"09:{31+i}" for i, b in enumerate(tape[:15])):
        yield _fact("36:3+29:2", "开盘15分钟承接", None, "缺09:31至09:45完整成交分钟线")
        return
    move = 100*(F(tape[14]["close"])/prior-1)
    yield _fact("36:3+29:2", "开盘15分钟承接", move > max(0, gap),
                f"09:45较前收 {_fmt(move)}%，须为正且高于撮合涨幅 {_fmt(gap)}%")


def _money(row, window, features, flow_days, scan_flows):
    """Keep order-size buckets separate. No turnover proxy or competing source fallback."""
    if features.get("scan_funds_missing") or not row.get("amount") or F(row["amount"]) <= 0:
        return
    wash = features.get("wash", {})
    orders = [item["big_net_cny"] for item in (wash, scan_flows[-1] if scan_flows else None) if item]
    if orders:
        change = 100*(F(row["price"])/F(row["prior"])-1)
        net = F(orders[0])
        if len(set(orders)) != 1:
            yield _fact("ZJ-03", "大单与涨跌方向", None, "同日大单分项冲突")
        else:
            result = None if not net or not change else net*change < 0
            yield _fact("ZJ-03", "大单净额与日涨跌反向", result,
                        f"大单净额 {_fmt(net)} 元，日涨跌 {_fmt(change)}%。零值无方向，不混入超大单")
    # Only the validated three-session total (analysis.js 535–544).
    chain = scan_flows or wash.get("flow_history")
    if not flow_days and chain and "main_inflow_3d_cny" in features and len(window) >= 3:
        flow_days = [f["main_net_cny"] for f in chain[-3:]]
    if flow_days and len(flow_days) == 3:
        total = F(features["main_inflow_3d_cny"])
        sequence = "、".join(f"{b['trade_date']} {_fmt(F(v))}" for b, v in zip(window[-3:], flow_days))
        yield _fact("ZJ-04", "三日主力净额合计为正", total > 0,
                    f"{sequence}，合计 {_fmt(total)} 元。按原件口径，不代表实际持仓或留存率")


def _closing(row):
    # Daily turnover is a separate observation, not a chip or money score.
    turn = row.get("turnover")
    if turn is not None:
        yield _fact("66:0+1", "日换手极值", F(turn) < F(1, 2) or F(turn) > 30,
                    f"实际换手 {_fmt(F(turn))}%，核对低于0.5%或高于30%")
    tape = row.get("minutes", {}).get("bars", [])
    if not tape:
        return
    bar = row.get("bar", {})
    # The closing auction starts at 14:57. Never require or synthesize
    # continuous trades at 14:58/59. Use the last continuous bar and match.
    tail = {b["end"][11:16]: b for b in tape[-31:]}
    if (not bar or "15:00" not in tail or any(f"14:{i}" not in tail for i in range(30, 58))
            or F(bar["high"]) <= F(bar["low"])):
        yield _fact("9:2+3:2", "尾盘价格承接", None, "缺14:30至14:57连续成交、收盘撮合或当日振幅")
        return
    close = F(row["price"])
    position = (close-F(bar["low"]))/(F(bar["high"])-F(bar["low"]))
    gain = 100*(close/F(tail["14:30"]["close"])-1)
    yield _fact("9:2+3:2", "尾盘价格承接", gain >= 0 and position >= F(65, 100),
                f"尾盘30分钟涨跌 {_fmt(gain)}% 须非负，收盘区间位置 {_fmt(100*position)}% 须至少65%。不推断买卖方向")


def _morning(tape):
    # charts.validate_minutes has already bound day, time zone, OHLC and units.
    bars = []
    for i, item in enumerate(tape[:30], 1):
        if item["end"][11:16] != ("10:00" if i == 30 else f"09:{30+i:02}") or F(item["volume"]) <= 0:
            break
        bars.append({k: F(item[k]) for k in ("open", "high", "low", "close", "volume", "amount")})
    if len(bars) < 15:
        yield _fact("JP-03", "开盘兑现", None, "缺开盘至09:45连续有量分钟线")
        return
    start, mid = bars[0]["open"], bars[14]["close"]
    yield _fact("JP-03", "开盘兑现", mid < start, f"开盘至09:45回落 {_fmt(100*(1-mid/start))}%" if mid < start else "09:45未低于开盘价")
    if len(bars) < 30:
        yield _fact("LX-02", "早盘量能跟随", None, "缺开盘至10:00连续有量分钟线，均价支撑也待补")
        return
    mult = sum(b["volume"] for b in bars[15:])/sum(b["volume"] for b in bars[:15])
    yield _fact("LX-02", "早盘量能跟随", bars[-1]["close"] > mid > start and mult > 1,
                f"开盘、09:45、10:00 价格 {_fmt(start)}、{_fmt(mid)}、{_fmt(bars[-1]['close'])}，后段量为前段 {_fmt(mult)} 倍")
    cash = qty = 0
    averages = []
    note = None
    for i, b in enumerate(bars):
        if not b["amount"] or not b["low"]-F(11, 1000) <= b["amount"]/b["volume"] <= b["high"]+F(11, 1000):
            yield _fact("LX-01", "分时均价支撑", None, "分钟量额口径不可核")
            return
        cash += b["amount"]
        qty += b["volume"]
        averages.append(cash/qty)
        if i >= 15:
            prev = bars[i-1]
            if (prev["low"] <= averages[i-2] <= prev["high"] and b["low"] >= prev["low"]
                    and b["close"] > prev["close"] and b["close"] >= averages[i]):
                note = f"{tape[i]['end'][11:16]} 回升，偏离累计成交均价 {_fmt(100*(b['close']/averages[i]-1))}%"
    yield _fact("LX-01", "分时均价支撑", note is not None, note or "09:46 至10:00 未确认回踩后回升")


def _context(row, features, width, bars):
    move = features.get("sector_pct")
    if move is not None:
        yield _fact("75:0", "同期板块涨幅至少2%", F(move) >= 2, f"同批实报 {_fmt(F(move))}%")
    if width and width[1] >= 10 and F(row["price"]) > F(row["prior"]):
        yield _fact("68:0+1", "全行业仅本股上涨", width[0] == 1, f"上涨 {width[0]} 家，共 {width[1]} 家")
    if len(bars) >= 10 and all(b["amount"] is not None and b["turnover"] is not None
                               and b["turnover"] <= 100 for b in bars[-10:]):
        yield _fact("57:3", "持续低流动性",
                    all(b["amount"] < 10**7 and b["turnover"] < F(1, 2) for b in bars[-10:]),
                    "连续10日逐日成交额低于1000万元且换手低于0.5%")
    board = features.get("closing_board")
    if board and board["streak"] >= 3 and len(bars) >= 3:
        v = [b["volume"] for b in bars[-3:]]
        shrink = v[0] > v[1] > v[2]
        yield _fact("40:0", "连续封板量递减", shrink, f"同批收盘连板 {board['streak']} 天，近三日成交股数 " +
                    "、".join(map(str, v)))
        if shrink and bars[-1]["turnover"] is not None:
            yield _fact("20:2", "连续缩量板低换手", bars[-1]["turnover"] <= 1,
                        f"换手率 {_fmt(bars[-1]['turnover'])}%，核对上限1%")


def _preferences(row, features, bars):
    if not re.fullmatch(r"(?:SH:stock:60|SZ:stock:00)[0-9]{4}", row["entity_id"]):
        return
    cap = features.get("total_cap_cny")
    if cap is not None:
        value = F(cap)/10**8
        band = "优先市值段" if 50 <= value <= 150 else "备选市值段，活跃性待核" if 30 <= value < 50 else "范围外"
        yield _fact("size", "个人偏好 · 总市值", band, f"{_fmt(value)} 亿元，独立于流通市值条件")
    if len(bars) >= 3:
        n = 0
        for b in reversed(bars):
            if b["close"] <= b["open"]:
                break
            n += 1
        if n == len(bars):
            yield _fact("candles", "个人偏好 · 连阳", None, "窗口内全部收阳，缺起点")
        elif n >= 3:
            gain = 100*(bars[-1]["close"]/bars[-n-1]["close"]-1)
            yield _fact("candles", "个人偏好 · 连阳", gain <= 10,
                        f"连续{n}根收阳，按首根前收计算累计涨幅 {_fmt(gain)}%，上限10%")
        else:
            yield _fact("candles", "个人偏好 · 连阳", False, f"连续{n}根收阳，不足3根")


def observations(row, window, bases, features, width, run, cutoff, evidence, ref, *, auction, flow_days, scan_flows):
    """Newest-first bases and oldest-first bars from the same transaction."""
    if not (window or row.get("minutes") or features.get("sector_pct") is not None or width):
        return None
    size = 0
    for basis in bases:
        if basis is None or basis != bases[0]:
            break
        size += 1
    raw = _bars(window[-size:], row, run["trade_date"], cutoff) if size else []
    bars = []
    for b in reversed(raw):
        v = b["volume"]
        if not v or v.denominator != 1 or v >= 2**53 or b["action"] != "none":
            break
        bars.append(b)
    bars.reverse()
    facts = list(_context(row, features, width, bars))
    if row["status"] == "blocked":
        return dict(days=len(bars), facts=[], paused=True)
    daily = row.get("bar", {})
    origin = ref.get("quote_origin", {})
    upstream = origin.get("origins", {}).get(row["entity_id"], origin).get("upstream")
    if (daily.get("float_cap_cny") and row.get("amount") and F(row["amount"]) > 0
            and daily.get("source") == evidence["source"] == row.get("quote_source", run["source"])
            and daily.get("source_time") == row["source_time"] and evidence.get("amount_unit") == "CNY"
            and evidence.get("amount") == F(row["amount"])
            and evidence["bar"]["payload"]["known_at"] == evidence["known_at"]
            and upstream and evidence["bar"]["payload"]["upstream"] == upstream):
        facts.append(_fact("LX-03", "成交额占流通市值",
                           _fmt(100*F(row["amount"])/F(daily["float_cap_cny"]))+"%", "同源收盘金额，非换手率"))
    if row.get("minutes"):
        facts.extend(_morning(row["minutes"]["bars"]))
    facts.extend(_money(row, window, features, flow_days, scan_flows))
    facts.extend(_opening(row, *auction))
    facts.extend(_closing(row))
    facts.extend(_preferences(row, features, bars))
    limited = daily.get("limit_pct") or (daily.get("upper_limit") and daily.get("lower_limit"))
    if row["status"] in ("eligible", "no_match") and limited:
        facts.extend(_daily(bars))
    else:
        facts.append(_fact("gate", "日线组合待核", None, "原判受限、证据不完整或适用限价待核"))
    return dict(version="9afcee50.2", days=len(bars), facts=facts)
