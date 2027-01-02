"""Bollinger/Williams research on one contiguous, already closed daily series.

No pool registration, grading, trade, or promotion. Input adapters own the
session, identity, timestamp and continuity checks before calling _series.
"""
from collections import deque
from math import isfinite

from .evaluation import _value
from .facts import _check
from .history_features import _std
from .history_technical import smooth

VERSION = "boll-williams-1"
GROUP = "布林威廉研究"
NAMES = ("1.0", "2.0-MA60", "新版-MA20-WR", "波段组合")


def _bar(close, high=None, low=None, volume=None):
    c, h, lo, v = (None if x is None else _value(x) for x in (close, high, low, volume))
    _check(c is not None and c > 0 and (h is None or h >= c) and (lo is None or 0 < lo <= c),
           "日线收盘或高低价异常")
    _check(v is None or (0 < v < 2**53 and v.denominator == 1), "日成交股数异常")
    return c, h, lo, None if v is None else int(v)


def _signals(today, prev, falling, up20, up60):
    """Strict on today's side of the crossing. Do not backfill an undefined PB."""
    pb, old = today["pb"], prev.get("pb")
    entries = dict.fromkeys(NAMES)
    checks = dict(prior_three_falling=falling, ma20_up=up20, ma60_up=up60)
    if old is None or pb is None:
        return dict(entries=entries, exits=None, checks=checks)
    exits = [level for level in (1, 0.5) if old >= level > pb]
    checks.update(cross_bw=old <= prev["bw"] and pb > today["bw"],
                  cross_zero=old <= 0 < pb, cross_half=old <= 0.5 < pb)
    if prev.get("hist") is None or today["hist"] is None:
        return dict(entries=entries, exits=exits, checks=checks)
    rising = today["hist"] > prev["hist"]
    above = today["dif"] > today["dea"]
    checks.update(hist_up=rising, hist_non_decreasing=today["hist"] >= prev["hist"], dif_above=above)
    base = checks["cross_bw"] and checks["hist_non_decreasing"] and not falling
    entries[NAMES[0]] = base
    if up60 is not None:
        entries[NAMES[1]] = base and today["above60"] and up60
    if today["wrma"] is not None and prev.get("wrma") is not None:
        checks["wrma_down"] = today["wrma"] < prev["wrma"]
        entries[NAMES[2]] = (base and today["above20"] and up20
                             and today["wrma"] < 0.8 and checks["wrma_down"])
    # The first arm does not depend on volume. The second needs a complete OBV window.
    lower = checks["cross_zero"] and rising and above
    half = checks["cross_half"] and rising and above
    if half:
        half = today["obv_above"]
    checks.update(lower_arm=lower, middle_arm=half)
    entries[NAMES[3]] = lower or half
    return dict(entries=entries, exits=exits, checks=checks)


def _series(bars):
    """Yield each prefix once. Never re-seed EMA on a moving slice of history."""
    closes = [b[0] for b in bars]
    prices = list(map(float, closes))
    # Each EMA is seeded by its own initial full SMA. Align by date, not array index.
    dif = [a-b for a, b in zip(smooth(prices, 12)[14:], smooth(prices, 26))]
    dea = smooth(dif, 9)
    wrs, obvs = deque(maxlen=3), deque(maxlen=30)
    prev = {}
    for i, (close, high, low, volume) in enumerate(bars):
        n = i+1
        mid = sd = upper = lower = pb = bw = ma60 = wr = wrma = obv = obv_ma = None
        above20 = above60 = up20 = up60 = obv_above = None
        if n >= 20:
            window = closes[n-20:n]
            mean = sum(window) / 20
            mid = float(mean)
            above20 = close > mean
            sd = 0.0 if min(window) == max(window) else _std(prices[n-20:n])
            upper, lower = mid+2*sd, mid-2*sd
            # Algebraically (C-lower)/(upper-lower), with an exact midline tie.
            if sd > 0:
                pb = 0.5 + float(close-mean)/(4*sd)
            if mid > 0:
                bw = 0.6 * (4*sd) / mid
            _check(all(x is None or isfinite(x) for x in (mid, sd, upper, lower, pb, bw)),
                   "价格量级无法计算布林带")
            if n > 20:
                up20 = close > closes[i-20]
        if n >= 60:
            mean60 = sum(closes[n-60:n]) / 60
            ma60, above60 = float(mean60), close > mean60
            if n > 60:
                up60 = close > closes[i-60]
        if n >= 14:
            recent = bars[n-14:n]
            if all(b[1] is not None and b[2] is not None for b in recent):
                top, bottom = max(b[1] for b in recent), min(b[2] for b in recent)
                if top > bottom:
                    wr = (top-close)/(top-bottom)
        if wr is None:
            wrs.clear()
        else:
            wrs.append(wr)
            if len(wrs) == 3:
                wrma = float(sum(wrs)/3)
        if volume is None:
            obvs.clear()
        else:
            # Same seed and signed-share convention as history_technical.TA_OBV.
            obv = (obvs[-1] + volume*((close > closes[i-1]) - (close < closes[i-1]))
                   if obvs else volume)
            obvs.append(obv)
            if len(obvs) == 30:
                total = sum(obvs)
                obv_ma, obv_above = total/30, obv*30 > total
        line, signal = dif[n-26] if n >= 26 else None, dea[n-34] if n >= 34 else None
        today = dict(bars=n, mid=mid, sd=sd, upper=upper, lower=lower, pb=pb, bw=bw,
                     above20=above20, ma60=ma60, above60=above60, dif=line, dea=signal,
                     hist=2*(line-signal) if signal is not None else None,
                     wr=float(wr) if wr is not None else None, wrma=wrma, obv=obv,
                     obv_ma30=obv_ma, obv_above=obv_above)
        falling = closes[i-3] > closes[i-2] > closes[i-1] if i >= 3 else None
        yield today | _signals(today, prev, falling, up20, up60)
        prev = today
