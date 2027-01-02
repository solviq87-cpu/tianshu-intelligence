"""Close-only research projection for the original pre-breakout pool.

Independent calculations reviewed against V6_BO @
9afcee50a5de318aa48b6bfa10e152120ec534f1, server.js 3125–3135, 19945–46,
20207–13, 21179–98, 21226–21411, analysis.js 82 and 1569–1679,
src/core/kline-score-rows.js 5–18. The 17-axis model lives in frontier.
No early-window replay, cached membership, news attribution or buy signal.
"""

from collections import defaultdict
from fractions import Fraction
import re

from contracts.daily_eligibility import warning_name
from contracts.observation import parse_timestamp
from .facts import _check, _previous
from .catchup import _components
from .daily_patterns import _bars, _count, _number, _positive
from .frontier import _SCAN, _bins, _fixed, _predict_scan
from .pool_receipt import market_receipt, missing, projection, sequence


RESERVE_FIELDS = ("snapshot_at", "sectors")
_NAME = "蓄势池"
_MEMBER = {"entity_id", "pct", "streak", "main_inflow_cny", "main_pct", "float_cap_cny"}


def _reported_pct(value, measured):
    # Respect the published precision at a filter boundary. The quote must
    # either be exact or be the corresponding two-decimal published reading.
    return value == measured or (value * 100).denominator == 1 and abs(value - measured) <= Fraction(1, 200)


def _quote(item, row, sealed, prior, receipt):
    key = row["entity_id"]
    pct, net, main = (_number(item[k]) for k in ("pct", "main_inflow_cny", "main_pct"))
    cap, streak = _positive(item["float_cap_cny"]), _count(item["streak"])
    bar = row.get("bar") or {}
    observed = _positive(bar.get("float_cap_cny"))
    from_bar = cap is None
    if from_bar:
        # The roster's snapshot is the measurement time, not the later
        # publication of the sector summary. Never borrow a later valuation.
        if not (observed and bar.get("source") and bar.get("source_time") and bar.get("received_time")
                and parse_timestamp(receipt["snapshot_at"]) == parse_timestamp(bar["source_time"])
                <= parse_timestamp(bar["received_time"]) <= parse_timestamp(receipt["known_at"])):
            return None
        cap = observed
    else:
        _check(observed in (None, cap), "流通市值冲突")
    upper = _positive(bar.get("upper_limit"))
    amount = _positive(row.get("amount"))
    if None in (pct, net, main, cap, streak, upper, amount):
        return None
    price, reference = _positive(row["price"]), _positive(row["prior"])
    _check((key in sealed) == (streak > 0) == (price == upper), "封板、连板或限价冲突")
    _check(not streak or key not in prior or streak == prior[key] + 1, "连板与前日不符")
    _check(_reported_pct(pct, (price / reference - 1) * 100), "原涨幅与行情冲突")
    _check(abs(net) <= amount and abs(main) <= 100 and _reported_pct(main, net * 100 / amount),
           "主力净额、净占比与成交额冲突")
    return key, float(pct), float(main), float(cap), from_bar, streak


def _boards(run, data, rows, sealed):
    groups = sequence(data["sectors"])
    if groups is None:
        return None
    roster = defaultdict(set)
    for key, row in rows.items():
        roster[row["sector"]].add(key)
    sizes = (run.get("context") or {}).get("sector_sizes", {})
    if "未知" in roster or any(n != len(roster.get(k, ())) for k, n in sizes.items()):
        return None
    prior = (run.get("rotation_evidence") or {}).get("previous_streaks", {})
    boards, heights = {}, {}
    for group in groups:
        _check(isinstance(group, dict) and group.keys() == {"name", "pct", "main_inflow_cny", "members"},
               "蓄势板块原件字段不符")
        name = group["name"]
        _check(isinstance(name, str) and name in roster and name not in boards, "板块重复或与名册冲突")
        pct, net = _number(group["pct"]), _number(group["main_inflow_cny"])
        stocks = _components(group["members"], _MEMBER, roster[name])
        if stocks is None or pct is None or net is None:
            return None
        quotes = []
        for stock in stocks:
            info = _quote(stock, rows[stock["entity_id"]], sealed, prior, data)
            if info is None:
                return None
            heights[info[0]] = info[-1]
            quotes.append(info)
        boards[name] = float(pct), net, quotes[:60]
    if boards.keys() != roster.keys():
        return None

    # The first branch breaks ties in seal publication order. The fallback
    # has a separate board order and deliberately carries zero seal points.
    groups = defaultdict(list)
    for key in data["current_seals"]["items"]:
        groups[rows[key]["sector"]].append(heights[key])
    hot = {}
    for name, levels in groups.items():
        n, high = len(levels), max(levels)
        if n >= 2 or high >= 2 or boards[name][0] >= 2:
            hot[name] = 10*n + 8*high - (6 if n == 1 else 0), n, high
    if len(hot) < 2:
        # Fallback traverses the source's net-inflow ranking before
        # truncation, even when the incoming sector rows are unsorted.
        for name in sorted(boards, key=lambda k: boards[k][1], reverse=True):
            pct, net, _ = boards[name]
            if len(hot) == 8:
                break
            if name not in hot and pct >= 2.5 and net > 0:
                hot[name] = int(_fixed(pct * 6, 0)), 0, 0
    ordered = sorted(hot, key=lambda name: -hot[name][0])[:6]
    return [(hot[name][1], hot[name][2], boards[name][2]) for name in ordered]


def _profile(bars, price):
    """Volume at close is an approximation. It cannot measure holdings."""
    prices = [float(b["close"]) for b in bars]
    low = min(prices)
    step = (max(prices) - low) / 30
    if not step:
        return 0, "收盘价全平，无法分桶"
    volume = [0.0] * 30
    total = 0.0
    for close, bar in zip(prices, bars):
        amount = float(bar["volume"])
        volume[min(int((close - low) / step), 29)] += amount
        total += amount
    centers = [float(_fixed(low + (i + .5) * step)) for i in range(30)]
    for center, observed in zip(centers, volume):
        if center > price and observed >= .12 * total:
            if _fixed((center / price - 1) * 100, 4) <= 5:
                return -4, "上方 5% 内有历史成交密集区"
            break
    peak = max(volume)
    if _fixed(peak / total * 100, 1) >= 25 and price >= centers[volume.index(peak)] * 1.02:
        return 3, "已站上历史成交密集峰"
    return 0, "历史成交分布未触发调整"


def _volume(bars):
    volumes = [float(b["volume"]) for b in bars[-20:]]
    recent = volumes[-10:]
    directions = [float(b["pct"]) for b in bars[-10:]]
    up = [v for v, p in zip(recent, directions) if p > .3]
    down = [v for v, p in zip(recent, directions) if p < -.3]
    if up and down and (sum(up)/len(up)) / (sum(down)/len(down)) < .9:
        return -4, "上涨日均量低于下跌日均量的九成"
    ratio = (sum(volumes[-5:])/5) / (sum(volumes)/20)
    threshold = sum(recent)/10 * 3
    if sum(v > threshold for v in recent) >= 2:
        return (-4 if ratio < 1 else -2), "近十日至少两日成交量超过十日均量三倍"
    if ratio < .6:
        return -2, "五日均量低于二十日均量的六成"
    if up and down:
        return 2, "完整二十日量能检查通过"
    return 0, "量能方向样本不足，未调整"


def _price_window(bars):
    price = float(bars[-1]["close"])
    average = sum(float(b["close"]) for b in bars[-5:]) / 5
    amount = sum(float(b["amount"]) for b in bars[-6:-1]) / 5
    multiple = _fixed(float(bars[-1]["amount"]) / amount)
    low = min(float(b["low"]) for b in bars[-10:])
    top = max(float(b["high"]) for b in bars[-20:])
    amplitude = _fixed((max(float(b["high"]) for b in bars[-10:]) - low) / low * 100, 1)
    gap = _fixed((top - price) / top * 100, 1)
    return price, average, multiple, amplitude, gap


def _score(bars, model, n, height, quote):
    _, pct, main, cap, from_bar, _ = quote
    price, average, multiple, amplitude, gap = _price_window(bars)
    profile, profile_why = _profile(bars, price)
    volume, volume_why = _volume(bars)
    raw = 30 + min(3.5*n, 22) + min(max(0, height-1)*4, 12)
    raw += 10 if multiple >= 1.5 else 5 if multiple >= Fraction(6, 5) else 0
    raw += min(max(0, main)*1.5, 12) + 6*(price > average) + 6*(gap >= 5)
    raw += 5*(amplitude <= 25) + 4*(pct <= 1.5) + profile + volume
    p, base, _ = model
    rate = _fixed(p * 100, 1)
    learned = min(95, max(20, int(20 + float(rate)*2.2 + .5)))
    score = min(88, max(20, int(raw*.45 + learned*.55 + .5)))
    cap_yi = _fixed(cap / 1e8, 1)
    included = cap_yi >= 35 or rate >= 25 or score >= 80
    why = [f"原规则分 {score}，非概率。流通市值 {cap_yi} 亿" + ("（同股同刻日线原件）" if from_bar else ""),
           f"同一全市场模型次日触及或接近涨停 {rate}%，训练基线 {_fixed(base*100, 1)}%",
           f"主力净占比 {main}%，涨幅 {pct}%，成交额为前五日均值 {multiple} 倍",
           f"{'站上' if price > average else '未站上'}五日均线，距二十日高点 {gap}%，十日振幅 {amplitude}%",
           f"按收盘价近似分布，{profile_why}（{profile:+d}）", f"{volume_why}（{volume:+d}）"]
    return included, score, why


def _history(record, row, frontier):

    if not record or len(record) < 60:
        return None
    history = record[-60:]
    _check(history[-1]["snapshot_id"] == row["snapshot_id"]
           and all(b["entity_id"] == row["entity_id"] and parse_timestamp(b["as_of"]) <= frontier["cutoff"]
                   for b in history), "蓄势窗口与同批信号不符")
    bars = _bars(history, row, frontier["day"], frontier["cutoff"])
    if (len(bars) < 60 or any(not b["volume"] or not b["limit_pct"] or b["pct"] is None
                              or abs(b["pct"]) > 100 for b in bars)
            or any(not b["amount"] for b in bars[-6:])):
        return None
    _check(all(a["trade_date"] == _previous(b["trade_date"]) and a["close"] == b["prior"]
               for a, b in zip(bars, bars[1:])), "蓄势日线或前收不连续")
    return bars


def reserve_projection(run, packet, *, frontier, histories, member):
    """Caller binds licensed market receipts and continuous unadjusted bar windows."""
    if packet is None:
        return {}, {}
    receipt = market_receipt(run, packet, RESERVE_FIELDS)
    if receipt is None or not frontier or not frontier["complete"] or _SCAN not in frontier["models"]:
        return missing(_NAME, run, "缺收盘全量原件、同批名册或原全市场模型")
    data, rows, sealed = receipt
    _check(frontier["signals"] == {k: r["signal_id"] for k, r in rows.items()}
           and frontier["day"] == run["trade_date"] and frontier["cutoff"] == parse_timestamp(run["as_of"]),
           "蓄势与原模型的信号、交易日或时点冲突")
    close = parse_timestamp(run["trade_date"] + "T15:00:00+08:00")
    if not data["snapshot_at"] or parse_timestamp(data["snapshot_at"]) != close:
        return missing(_NAME, run, "缺收盘原件，盘中不借用日终统计回填")
    boards = _boards(run, data, rows, sealed)
    if boards is None:
        return missing(_NAME, run, "缺完整板块、成分、封板、主力或市值依据")
    ranked = []
    for n, height, quotes in boards:
        waiting = [q for q in quotes if not (n and q[-1]) and -1.5 <= q[1] <= 4
                   and not warning_name(q[0], rows[q[0]]["name"])
                   and not re.search(r"^S|^\*ST|退", rows[q[0]]["name"], re.I)]
        waiting.sort(key=lambda q: -(q[2]*2 + q[1]))
        for quote in waiting[:6]:
            key = quote[0]
            row = rows[key]
            bars = _history(histories.get(key), row, frontier)
            if bars is None:
                return missing(_NAME, run, "候选缺可核六十日价量、前收、限幅或实测成交额")
            # Use the very same zt target, without the other pool's prefilter.
            model = _predict_scan(frontier["models"][_SCAN], _bins(_SCAN, bars), 1)
            if model is None:
                return missing(_NAME, run, "候选缺有效涨停目标基线或分档统计，未排名")
            included, score, why = _score(bars, model, n, height, quote)
            if included:
                why.append(f"{row['sector']}封板 {n} 只，最高 {height} 板" if n else
                           f"{row['sector']}按板块涨幅与正净流入补入，不计封板分")
                ranked.append((score, row, why))
    ranked.sort(key=lambda x: -x[0])
    return projection(_NAME, [(row, why) for _, row, why in ranked[:12]], member,
                      "仅收盘研究，前六板块各取六只复核，按原规则分取前十二。未推算盘中或新闻归因")
