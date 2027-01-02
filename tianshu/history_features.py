"""Read-only daily diagnostics, never a source of strategy or risk scores.

Definition index: microsoft/qlib@8a165037314818e6d6b93dc165841e5582063a74
qlib/contrib/data/loader.py, Alpha158DL. Independent full-window calculation
on raw local bars. No price adjustment, imputation or cross-sectional fitting.
Comparison identifiers use the following public definition indexes:
  arxiv.org/abs/1601.00991 (WQ), GTJA short-horizon factors (GT)
  dolphindb/DolphinDBModules@ba9f0922bea958aa30ffa1f3282e88ad548af3ac
  TA-Lib/ta-lib@86e8a519c0ce32a8202340befd117ee7738597a2
No external implementation is loaded or run. Overlaps are intentional checks,
not additional votes. The values have no proven out-of-sample performance.
"""
from math import isfinite, sqrt, log1p
from statistics import fmean

VERSION = "8a165037314818e6d6b93dc165841e5582063a74"
EPS = 1e-12


def _corr(a, b):
    u, v = fmean(a), fmean(b)
    x = [i-u for i in a]
    y = [j-v for j in b]
    den = sqrt(sum(i*i for i in x)*sum(j*j for j in y))
    return sum(i*j for i, j in zip(x, y))/den if den > EPS else None


def _std(xs):
    m = fmean(xs)
    return sqrt(sum((x-m)**2 for x in xs)/(len(xs)-1))


def _balance(out, label, series):
    delta = [b-a for a, b in zip(series, series[1:])]
    up = sum(d for d in delta if d > 0)
    down = -sum(d for d in delta if d < 0)
    den = up+down+EPS
    out.update({label+"P": up/den, label+"N": down/den, label+"D": (up-down)/den})


def _rolling(bars, n):
    tail = bars[-n:]
    if len(tail) < n:
        return {}
    _, h, low, c, vol = map(list, zip(*tail))
    close = c[-1]
    top, bottom = max(h), min(low)
    sorted_c = sorted(c)

    def quantile(q):
        pos = (n-1)*q
        i = int(pos)
        return (sorted_c[i]+(pos-i)*(sorted_c[i+1]-sorted_c[i]))/close

    mid, mean = (n-1)/2, fmean(c)
    slope = sum((i-mid)*(x-mean) for i, x in enumerate(c))/(n*(n*n-1)/12)
    r = _corr(range(n), c)
    imax, imin = h.index(top)+1, low.index(bottom)+1
    rank = (sum(v < close for v in c)+(c.count(close)+1)/2)/n
    out = dict(MA=mean/close, STD=_std(c)/close, BETA=slope/close, RSQR=r*r if r is not None else None,
               RESI=(close-mean-mid*slope)/close, MAX=top/close, MIN=bottom/close,
               QTLU=quantile(.8), QTLD=quantile(.2), RANK=rank, RSV=(close-bottom)/(top-bottom+EPS),
               IMAX=imax/n, IMIN=imin/n, IMXD=(imax-imin)/n)
    if all(v is not None for v in vol):
        out.update(VMA=fmean(vol)/(vol[-1]+EPS), VSTD=_std(vol)/(vol[-1]+EPS),
                   CORR=_corr(c, [log1p(v) for v in vol]))
    if len(bars) > n:
        prev = bars[-n-1]
        prices = [prev[3]]+c
        moves = [b/a for a, b in zip(prices, c)]
        up, down = sum(x > 1 for x in moves), sum(x < 1 for x in moves)
        out.update(ROC=prev[3]/close, CNTP=up/n, CNTN=down/n, CNTD=(up-down)/n)
        _balance(out, "SUM", prices)
        if all(v is not None for v in vol):
            w = [abs(x-1)*v for x, v in zip(moves, vol)]
            out["WVMA"] = _std(w)/(fmean(w)+EPS)
            vs = [prev[4]]+vol
            if prev[4] is not None:
                _balance(out, "VSUM", vs)
                if all(v > 0 for v in vs[:-1]):
                    out["CORD"] = _corr(moves, [log1p(b/a) for a, b in zip(vs, vol)])
    return out


def _bars(points):
    bars = []
    for p in points[-61:]:
        try:
            o, h, low, c = (float(p[k]) for k in ("open", "high", "low", "close"))
            if not (0 < low <= min(o, c) <= max(o, c) <= h and isfinite(h)):
                raise ValueError
        except (TypeError, KeyError, ValueError, OverflowError):
            bars.clear()
            continue
        try:
            volume = float(p.get("volume"))
            if not isfinite(volume) or volume < 0:
                volume = None
        except (TypeError, ValueError, OverflowError):
            volume = None
        bars.append((o, h, low, c, volume))
    return bars


def diagnostics(points, turnover=None):
    bars = _bars(points)
    values = {}
    if bars:
        o, h, low, c, _ = bars[-1]
        span = h-low+EPS
        values.update(OPEN0=o/c, HIGH0=h/c, LOW0=low/c, KLEN=(h-low)/o)
        for key, v in (("KMID", c-o), ("KUP", h-max(o, c)), ("KLOW", min(o, c)-low),
                       ("KSFT", 2*c-h-low)):
            values[key], values[key+"2"] = v/o, v/span
        for n in (5, 10, 20, 30, 60):
            values.update({key+str(n): x for key, x in _rolling(bars, n).items()})
    from .history_technical import archived_components, extra, patterns
    return dict(version=VERSION, length=len(bars), comparisons=_comparisons(bars) | extra(bars) | patterns(bars),
                components=archived_components(points, turnover),
                values={k: v for k, v in values.items() if v is not None and isfinite(v)})


def _comparisons(bars):
    """Single-security daily probes. Return no values for unsupported inputs."""
    if not bars:
        return {}
    opens, highs, lows, closes, vols = map(list, zip(*bars))
    o, h, low, c, v = bars[-1]
    size = len(bars)
    typical = (c+h+low)/3
    out = dict(WQ101=(c-o)/(h-low+.001), GT126=typical, TA_TYPPRICE=typical, TA_MEDPRICE=(h+low)/2,
               TA_AVGPRICE=(o+h+low+c)/4, TA_WCLPRICE=(h+low+2*c)/4)
    if h > low:
        out["WQ54"] = -(low-c)/(low-h)*(o/c)**5
    if size >= 2:
        out.update(GT15=o/closes[-2]-1, TA_TRANGE=max(h, closes[-2])-min(low, closes[-2]))
        if v is not None and vols[-2] is not None:
            out.update(WQ12=((v > vols[-2])-(v < vols[-2]))*(closes[-2]-c),
                       GT178=(c/closes[-2]-1)*v)
    # Kakushadze, 101 Formulaic Alphas, Appendix A. Use exact decimal
    # comparisons at the piecewise boundaries, no epsilon in #53.
    if size >= 6:
        diff = [b-a for a,b in zip(closes[-6:], closes[-5:])]
        out["WQ9"] = diff[-1] if min(diff)>0 or max(diff)<0 else -diff[-1]
    if size >= 10 and c>low and closes[-10]>lows[-10]:
        def location(i):
            return (highs[i]-closes[i])/(closes[i]-lows[i])
        out["WQ53"] = location(-1)-location(-10)
    if size >= 20:
        from decimal import Decimal
        ceiling = list(map(lambda x: Decimal(str(x)), highs[-20:]))
        out["WQ23"] = highs[-3]-h if sum(ceiling)<20*ceiling[-1] else 0.
        if size >= 21:
            older, prior, last = [Decimal(str(closes[i])) for i in (-21,-11,-1)]
            bend = (older-2*prior+last)/10
            reverse = closes[-2]-c
            out["WQ46"] = -1 if bend>Decimal(".25") else 1 if bend<0 else reverse
            out["WQ49"] = 1 if bend<Decimal("-.1") else reverse
            out["WQ51"] = 1 if bend<Decimal("-.05") else reverse
    if size >= 6:
        out.update(GT14=c-closes[-6], GT18=c/closes[-6])
        if v is not None and vols[-6]:
            out["GT80"] = (v/vols[-6]-1)*100
    if size >= 7:
        out["GT20"] = (c/closes[-7]-1)*100
        if v is not None:
            out["GT29"] = (c/closes[-7]-1)*v
    for n, key, bias in ((6, "GT65", "GT66"), (12, "GT34", "GT31"), (24, None, "GT71")):
        if size >= n:
            avg = fmean(closes[-n:])
            if key:
                out[key] = avg/c
            out[bias] = (c/avg-1)*100
    for n, key in ((12, "GT53"), (20, "GT58")):
        if size > n:
            out[key] = 100*sum(b > a for a, b in zip(closes[-n-1:], closes[-n:]))/n
    for n, key in ((6, "GT11"), (20, "GT60")):
        if size >= n and all(b[1] > b[2] and b[4] is not None for b in bars[-n:]):
            out[key] = sum((2*d-b-a)/(b-a)*vol for _, b, a, d, vol in bars[-n:])
    if size >= 10 and None not in vols[-10:]:
        r = _corr(opens[-10:], vols[-10:])
        if r is not None:
            out["WQ6"] = out["GT139"] = -r
    if size >= 11:
        out["GT189"] = fmean(abs(closes[i]-fmean(closes[i-5:i+1])) for i in range(size-6, size))
        out.update(TA_MOM=c-closes[-11], TA_ROC=100*(c/closes[-11]-1), TA_ROCP=c/closes[-11]-1,
                   TA_ROCR=c/closes[-11], TA_ROCR100=100*c/closes[-11])
    if size >= 13 and v is not None:
        out["GT134"] = (c/closes[-13]-1)*v
    if size >= 20:
        # Same 20-session mean comparison as WQ23. Use integer-scaled
        # decimal comparison above so ties never flip due to binary rounding.
        out["GT38"] = out["WQ23"]
        den = sum(a-b for a, b in zip(opens[-20:], lows[-20:]))
        if den:
            out["GT118"] = 100*sum(a-b for a, b in zip(highs[-20:], opens[-20:]))/den
        if None not in vols[-20:] and sum(vols[-20:]):
            out["GT168"] = -v/fmean(vols[-20:])
        x = closes[-20:]
        mean = fmean(x)
        var = fmean((a-mean)**2 for a in x)
        slope = sum((i-9.5)*(a-mean) for i, a in enumerate(x))/665
        out.update(TA_SMA=mean, TA_STDDEV=sqrt(var), TA_VAR=var, TA_WMA=sum((i+1)*a for i, a in enumerate(x))/210,
                   TA_LINEARREG_SLOPE=slope, TA_LINEARREG=mean+slope*9.5, TA_LINEARREG_INTERCEPT=mean-slope*9.5,
                   TA_MIDPOINT=(min(x)+max(x))/2, TA_MIDPRICE=(max(highs[-20:])+min(lows[-20:]))/2)
    if size >= 21:
        out.update(GT88=(c/closes[-21]-1)*100, GT106=c-closes[-21])
    if size >= 26 and None not in vols[-26:] and sum(vols[-12:]):
        out["GT145"] = 100*(fmean(vols[-9:])-fmean(vols[-26:]))/fmean(vols[-12:])
    if v is not None:
        out["GT150"] = typical*v
    return {k: val for k, val in out.items() if isfinite(val)}


def followup(points, index, day):
    """Descriptive changes AFTER observation. Never used by feature generation."""
    start = next((i for i, p in enumerate(points) if p["time"] == day), None)
    benchmark = dict(index or ())
    out = []
    for n in (1, 5, 10):
        item = {"bars": n, "state": "后续不足"}
        out.append(item)
        if start is None or start+n >= len(points):
            continue
        path = points[start:start+n+1]
        item["end"] = path[-1]["time"]
        item["state"] = "价格缺证"
        if any(a["time"] >= b["time"] for a, b in zip(path, path[1:])):
            continue
        if any(p.get("close") is None or float(p["close"]) <= 0 for p in path):
            continue
        closes = [float(p["close"]) for p in path]
        change = 100*(closes[-1]/closes[0]-1)
        moves = [100*(b/a-1) for a, b in zip(closes, closes[1:])]
        item.update(state="指数缺证", change=round(change, 4),
                    volatility=round(_std(moves), 4) if n > 1 else None)
        levels = [benchmark.get(p["time"]) for p in path]
        if any(x is None or float(x) <= 0 for x in levels):
            continue
        base = 100*(float(levels[-1])/float(levels[0])-1)
        item.update(state="日期已对齐", benchmark=round(base, 4), difference=round(change-base, 4))
    return out
