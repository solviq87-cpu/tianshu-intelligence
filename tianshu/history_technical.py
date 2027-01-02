"""Independent end-of-window diagnostics. Inputs are the last contiguous raw bars."""
from statistics import fmean


def smooth(values, n, alpha=None):
    if len(values) < n:
        return []
    a = 2/(n+1) if alpha is None else alpha
    out = [fmean(values[:n])]
    for value in values[n:]:
        out.append(out[-1]+a*(value-out[-1]))
    return out


def extra(bars):
    if not bars:
        return {}
    o, h, low, c, v = map(list, zip(*bars))
    size = len(c)
    out = {"TA_BOP": (c[-1]-o[-1])/(h[-1]-low[-1]) if h[-1]>low[-1] else 0.}
    ma = smooth(c, 20)
    double = smooth(ma, 20)
    triple = smooth(double, 20)
    if ma:
        out["TA_EMA"] = ma[-1]
        mean = fmean(c[-20:])
        dev = fmean((x-mean)**2 for x in c[-20:])**.5
        out["TA_BBANDS"] = [mean+2*dev, mean, mean-2*dev]
        out["TA_TSF"] = mean+10.5*sum((i-9.5)*(x-mean) for i,x in enumerate(c[-20:]))/665
    if double:
        out["TA_DEMA"] = 2*ma[-1]-double[-1]
    if triple:
        out["TA_TEMA"] = 3*(ma[-1]-double[-1])+triple[-1]
    if size >= 26:
        out["TA_PPO"] = 100*(fmean(c[-12:])/fmean(c[-26:])-1)
    if size >= 34:
        line = [x-y for x,y in zip(smooth(c[14:],12), smooth(c,26))]
        signal = smooth(line,9)[-1]
        out["TA_MACD"] = [line[-1],signal,line[-1]-signal]
    delta = [b-a for a,b in zip(c,c[1:])]
    if size >= 31:
        adaptive = c[29]
        for i in range(30,size):
            distance = sum(map(abs,delta[i-30:i]))
            efficiency = abs(c[i]-c[i-30])/distance if distance else 1
            adaptive += (2/31+efficiency*(2/3-2/31))**2*(c[i]-adaptive)
        out["TA_KAMA"] = adaptive
    typical = [(a+b+d)/3 for a,b,d in zip(h,low,c)]
    if size >= 14:
        mean = fmean(typical[-14:])
        dev = fmean(abs(x-mean) for x in typical[-14:])
        if dev:
            out["TA_CCI"] = (typical[-1]-mean)/(.015*dev)
        high, bottom = max(h[-14:]), min(low[-14:])
        if high > bottom:
            out["TA_WILLR"] = 100*(c[-1]-high)/(high-bottom)
    if size >= 15:
        up = smooth([max(x,0) for x in delta],14,1/14)[-1]
        down = smooth([max(-x,0) for x in delta],14,1/14)[-1]
        if up+down:
            out["TA_RSI"] = 100*up/(up+down)
            out["TA_CMO"] = 100*(up-down)/(up+down)
        tr = [max(a,p)-min(b,p) for a,b,p in zip(h[1:],low[1:],c)]
        atr = smooth(tr,14,1/14)[-1]
        out.update(TA_ATR=atr, TA_NATR=100*atr/c[-1])
        hi = max(range(15),key=lambda i:(h[i-15],i))
        lo = max(range(15),key=lambda i:(-low[i-15],i))
        out.update(TA_AROON=[100*lo/14,100*hi/14],TA_AROONOSC=100*(hi-lo)/14)
        if size >= 28:
            pos, neg = [], []
            for i in range(1,size):
                a,b = h[i]-h[i-1], low[i-1]-low[i]
                pos.append(a if a>b and a>0 else 0)
                neg.append(b if b>a and b>0 else 0)
            plus, minus = sum(pos[:13]), sum(neg[:13])
            dx = []
            for a,b in zip(pos[13:],neg[13:]):
                plus,minus = plus*13/14+a,minus*13/14+b
                if plus+minus == 0:
                    break
                dx.append(100*abs(plus-minus)/(plus+minus))
            if len(dx)==size-14:
                out["TA_ADX"] = smooth(dx,14,1/14)[-1]
    if None not in v:
        out["TA_OBV"] = v[0]+sum(b*((a>0)-(a<0)) for a,b in zip(delta,v[1:]))
        flow = []
        for a,b,d,q in zip(h,low,c,v):
            flow.append((flow[-1] if flow else 0)+((2*d-a-b)/(a-b)*q if a>b else 0))
        out["TA_AD"] = flow[-1]
        if size >= 10:
            fast = slow = flow[0]
            for x in flow[1:]:
                fast += (x-fast)/2
                slow += 2*(x-slow)/11
            out["TA_ADOSC"] = fast-slow
        if size >= 15:
            cash = [b*q*((b>a)-(b<a)) for a,b,q in zip(typical[-15:],typical[-14:],v[-14:])]
            total = sum(map(abs,cash))
            if total:
                out["TA_MFI"] = 100*sum(max(x,0) for x in cash)/total
    if size >= 7:
        k = []
        for i in range(max(4,size-5),size):
            top, bottom = max(h[i-4:i+1]), min(low[i-4:i+1])
            k.append(100*(c[i]-bottom)/(top-bottom) if top>bottom else None)
        if None not in k[-3:]:
            out["TA_STOCHF"] = [k[-1],fmean(k[-3:])]
        if len(k)==5 and None not in k:
            d = [fmean(k[i:i+3]) for i in range(3)]
            out["TA_STOCH"] = [d[-1],fmean(d)]
    if size >= 30:
        x,y = h[-30:],low[-30:]
        a,b = fmean(x),fmean(y)
        sd = (sum((i-a)**2 for i in x)*sum((j-b)**2 for j in y))**.5
        if sd:
            out["TA_CORREL"] = sum((i-a)*(j-b) for i,j in zip(x,y))/sd
    if size >= 6:
        x,y = [[j/i-1 for i,j in zip(z[-6:],z[-5:])] for z in (h,low)]
        var = sum((i-fmean(x))**2 for i in x)
        if var:
            out["TA_BETA"] = sum((i-fmean(x))*(j-fmean(y)) for i,j in zip(x,y))/var
    return out

def patterns(bars):
    """Signed candle codes with conventional TA defaults; never recommendation flags."""
    if len(bars)<3:
        return {}
    o,h,low,c,_ = map(list,zip(*bars))
    body = [abs(a-b) for a,b in zip(c,o)]
    span = [a-b for a,b in zip(h,low)]
    top = [max(a,b) for a,b in zip(c,o)]
    bottom = [min(a,b) for a,b in zip(c,o)]
    opposite = (c[-1]>=o[-1]) != (c[-2]>=o[-2])
    sides = (top[-1]-top[-2], bottom[-2]-bottom[-1])
    engulf = 0
    if opposite and min(sides)>=0 and max(sides)>0:
        engulf = (1 if c[-1]>=o[-1] else -1)*(80 if min(sides)==0 else 100)
    out = dict(TA_CDLENGULFING=engulf)
    if len(c)>=11:
        out["TA_CDLDOJI"] = 100*int(body[-1] <= .1*fmean(span[-11:-1]))
    if len(c)>=12:
        short = body[-1]<fmean(body[-11:-1])
        upper,lower = h[-1]-top[-1],bottom[-1]-low[-1]
        tiny = .1*fmean(span[-11:-1])
        near = bottom[-1] <= low[-2]+.2*fmean(span[-7:-2])
        out["TA_CDLHAMMER"] = 100*int(short and lower>body[-1] and upper<tiny and near)
        out["TA_CDLSHOOTINGSTAR"] = -100*int(short and upper>body[-1] and lower<tiny and bottom[-1]>top[-2])
    if len(c)>=13:
        long = body[-3]>fmean(body[-13:-3]) and body[-1]>fmean(body[-11:-1])
        gap = top[-2]<bottom[-3] and body[-2]<=fmean(body[-12:-2])
        recovery = c[-3]<o[-3] and c[-1]>o[-1] and c[-1]>c[-3]+.3*body[-3]
        out["TA_CDLMORNINGSTAR"] = 100*int(long and gap and recovery)
    return out

def archived_components(points):
    """Use existing predicates on observed prices only, outside signal decisions."""
    from fractions import Fraction
    from .shortline_research import _daily
    bars = []
    for p in points:
        try:
            bar = {k: Fraction(str(p[k])) for k in ("open", "high", "low", "close", "volume")}
            if not (0 < bar["low"] <= min(bar["open"],bar["close"])
                    <= max(bar["open"],bar["close"]) <= bar["high"]
                    and bar["volume"] > 0 and bar["volume"].denominator == 1):
                raise ValueError
        except (ValueError, KeyError, ZeroDivisionError):
            bars.clear()
        else:
            bars.append(bar)
    return list(_daily(bars))
