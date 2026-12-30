"""Shared daily, auction, momentum and wash volume calculations."""
from decimal import Context, Decimal, ROUND_HALF_UP


def _rounded(value, places):
    # Source comparisons use binary64. Only the specified intermediate values
    # (moving averages and volume-profile bins) are rounded before comparison.
    return float(Decimal.from_float(float(value)).quantize(
        Decimal(1).scaleb(-places), context=Context(prec=300, rounding=ROUND_HALF_UP)))


def _avg(values):
    return sum(values) / len(values)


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
