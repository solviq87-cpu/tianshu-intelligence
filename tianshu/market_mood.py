"""Read-only market diagnostics. Never imported by scoring or order logic."""
from statistics import median
from math import isfinite

LEVELS = ("冰点", "过冷", "温和", "活跃", "过热")
BASE = 20


def describe(series, keys):
    """Past-only empirical quintiles. Require agreement, no weighted votes."""
    if len(series) <= BASE:
        return None, None
    window = series[-BASE-1:]
    if any(x.get(k) is None or not isfinite(float(x[k])) for x in window for k in keys):
        return None, None
    levels, moves = set(), set()
    for key in keys:
        vals = [float(x[key]) for x in window]
        now = vals[-1]
        if min(vals) == max(vals):
            return None, None
        below = sum(x < now for x in vals[:-1])
        ties = sum(x == now for x in vals[:-1])
        levels.add(min(4, (2*below+ties)*5//(2*BASE)))
        moves.add((now > vals[-2])-(now < vals[-2]))
    phase = "分歧" if -1 in moves and 1 in moves else "退潮" if moves == {-1} else None
    if moves == {1}:
        phase = "修复" if all(float(window[-2][k]) < median(float(x[k]) for x in window[:-1])
                            for k in keys) else "升温"
    return LEVELS[next(iter(levels))] if len(levels) == 1 else None, phase


def _stats(returns):
    ordered = sorted(returns)
    n = len(ordered)
    up = sum(x > 0 for x in ordered)
    down = sum(x < 0 for x in ordered)
    return dict(count=n, up=up, down=down, flat=n-up-down, breadth=100*up/n,
                middle=median(ordered), tail=ordered[(n-1)//10],
                losses=median(ordered[:down]) if down else None)


def history(market, research, windows):
    from .history_local import _RECORD
    days = next(i["series"] for i in market["indexes"] if i["code"] == "000001.SH")
    dates = [d for d, _ in days][-42:]
    if len(dates) != 42 or dates[-1] != market["day"] or sorted(set(dates)) != dates:
        return None
    codes = set()
    sample, latest = [], []
    def add(code, points):
        if code in codes:
            raise ValueError("重复证券")
        codes.add(code)
        if len(points) < 2 or [p[0] for p in points[-2:]] != dates[-2:]:
            return
        latest.append(100*(points[-1][1]/points[-2][1]-1))
        if [p[0] for p in points] == dates:
            sample.append(points)
    labels = {int(d.replace("-", "")): d for d in dates}
    for code, (raw, *_) in windows.items():
        add(code, [(labels.get(d), c, v, h) for d, _, h, _, c, _, v, _
                   in _RECORD.iter_unpack(raw[-42*_RECORD.size:])])
    for row in research.get("rows", []):
        add(row["entity"][-6:]+"."+row["entity"][:2],
            [(p["time"], float(p["close"]), p["volume"], float(p["high"])) for p in row["points"][-42:]])
    if not sample:
        return None
    series = []
    sectors = [s["series"][-42:] for s in market.get("sectors", [])
               if [d for d, _ in s["series"][-42:]] == dates]
    for i in range(21, 42):
        point = _stats([100*(p[i][1]/p[i-1][1]-1) for p in sample])
        paired = [p for p in sample if p[i][2] and p[i-1][2]]
        highs = [100*(p[i][1]/max(p[i][3], p[i-1][3])-1) for p in sample
                 if p[i-1][1] == max(t[1] for t in p[i-20:i])]
        point.update(day=dates[i], volume_count=len(paired), high_count=len(highs),
                     retreat=median(highs) if highs else None,
                     volume=100*(sum(p[i][2] for p in paired)/sum(p[i-1][2] for p in paired)-1) if paired else None,
                     sectors=len(sectors), persistent=sum(s[i][1]>s[i-5][1]>s[i-10][1] for s in sectors))
        series.append(point)
    level, phase = describe(series, ("breadth", "middle", "tail"))
    return dict(day=dates[-1], latest=_stats(latest), trend=series, level=level, phase=phase,
                read_at=market.get("local_history", {}).get("read_at"))


def close_metrics(day, previous):
    m = day["market"]
    if not (m["complete"] and day["timed"]):
        return
    m["distribution"] = _stats([100*float(x) for x in day["changes"].values()])
    sealed, opened = m["sealed"], m["opened"]
    if sealed is not None and opened is not None and sealed+opened:
        m["broken_pct"] = 100*opened/(sealed+opened)
    if not (day["comparable"] and previous.get("timed") and previous.get("sealed_ids") is not None):
        return
    old = previous["sealed_ids"]
    streaks = previous["streaks"]
    if not old <= streaks.keys() or not old <= day["linked"] or old & day["basis_gaps"]:
        return
    leaders = [e for e in old if streaks[e] >= 2]
    if leaders:
        m["chain_pct"] = 100*float(sum(day["changes"][e] for e in leaders)/len(leaders))
        m["chain_count"] = len(leaders)
        highs = [day["rows"][e].get("bar", {}).get("high") for e in leaders]
        if all(highs):
            m["chain_drawdown"] = median(100*(float(day["rows"][e]["price"])/float(h)-1)
                                         for e, h in zip(leaders, highs))


def close_mood(series):
    market, relay = [], []
    for m in series:
        if not m.get("distribution") or m.get("sealed") is None or m.get("down_limit") is None:
            market.append({})
            relay.append({})
            continue
        market.append(dict(**m["distribution"], balance=(m["sealed"]-m["down_limit"])/m["count"]))
        relay.append(dict(promotion=m["promotion_pct"], premium=m["previous_sealed_return_pct"],
                          chain=m.get("chain_pct"), draw=m.get("chain_drawdown"),
                          sealed_rate=100-m["broken_pct"] if "broken_pct" in m else None))
    return dict(market=describe(market, ("breadth", "middle", "tail", "balance")),
                relay=describe(relay, ("promotion", "premium", "chain", "draw", "sealed_rate")))


def recap(market, research, windows):
    """Summarize the verified day. No path back into pools, scores or dispatch."""
    mood = market.get("mood")
    if not mood or mood["day"] != market["day"]:
        return
    from .history_local import _RECORD
    rows = {r["code"]: r for r in market["rows"]}
    history = {}
    for code, (raw, *_) in windows.items():
        history[code] = [c for _,_,_,_,c,_,_,_ in _RECORD.iter_unpack(raw[-21*_RECORD.size:])]
    for item in research.get("rows", []):
        if item["points"][-1]["time"] == market["day"]:
            history[item["entity"][-6:]+"."+item["entity"][:2]] = [float(p["close"]) for p in item["points"][-21:]]
    for code, prices in history.items():
        if len(prices)<2 or code not in rows or not all(x>0 for x in prices):
            continue
        r = rows[code]
        tags = []
        if prices[-1] < prices[-2]:
            tags.append("相邻收跌")
            if len(prices)==21 and prices[-2]==max(prices[:-1]):
                tags.append("前高收跌")
        if prices[-1] > prices[-2] and "规则 · 相对强弱RS" in r.get("observed", ()):
            tags.append("相对强势收涨")
        r["recap"] = tags
    bench = next(i for i in market["indexes"] if i["code"]=="000001.SH")
    for point in mood["trend"]:
        day = point["day"]
        point["indices"] = []
        for index in market["indexes"]:
            pair = [(d,x) for d,x in index["series"] if d<=day][-2:]
            if len(pair)==2 and pair[-1][0]==day and all(x is not None and float(x)>0 for _,x in pair):
                point["indices"].append([index["name"], 100*(float(pair[1][1])/float(pair[0][1])-1)])
    for sector in market.get("sectors", []):
        series = sector["series"]
        if len(series)<11 or series[-1][0] != market["day"]:
            continue
        streak = 0
        for i in range(len(series)-1,0,-1):
            if series[i][1]<=series[i-1][1]:
                break
            streak += 1
        sector["up_days"] = streak
        recent = series[-1][1]>series[-6][1]
        older = series[-6][1]>series[-11][1]
        sector["rotation"] = ("连续两段收涨" if older else "转为收涨") if recent else ("前强后平跌" if older else "两段未收涨")
        if [d for d,_ in series[-6:]] == [d for d,_ in bench["series"][-6:]]:
            start, end = bench["series"][-6][1], bench["series"][-1][1]
            if start and end:
                sector["relative5"] = sector["returns"]["5"]-100*(float(end)/float(start)-1)
