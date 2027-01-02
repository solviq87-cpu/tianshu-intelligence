"""Read-only close cohorts and historical breadth. No membership or scoring writes."""
from collections import Counter, defaultdict
from decimal import Decimal
from statistics import median

from .facts import _check
from .collection_state import _RECORD
from .market import limit_result
from .market_mood import _stats, describe


def _lanes(market, sample, windows, minimum=22):
    days = [d for d, _ in next(t["series"] for t in market["indexes"] if t["code"] == "000001.SH")]
    _check(len(days) >= 42 and sorted(set(days)) == days and days[-1] == market["day"], "基准日期断点")
    labels = [int(d.replace("-", "")) for d in days]
    def rows():
        for code, (raw, *_) in windows.items():
            n = len(raw)//_RECORD.size
            if n < minimum or n > len(days):
                continue
            # Align by trading date, never shift a suspension into a different session.
            bars = list(_RECORD.iter_unpack(raw))
            if [b[0] for b in bars] == labels[-n:]:
                yield code, len(days)-n, [(b[4]/100, b[6], b[2]/100, b[1]/100, b[3]/100) for b in bars]
        for row in sample.get("rows", []):
            code = row["entity"][-6:]+"."+row["entity"][:2]
            points = row["points"][-len(days):]
            if code not in windows and len(points)>=minimum and [p["time"] for p in points] == days[-len(points):]:
                yield code, len(days)-len(points), [(float(p["close"]), int(p["volume"]), float(p["high"]),
                                                     float(p["open"]), float(p["low"])) for p in points]
    return days, rows()


def local_limits(row, item, day, page):
    """Same-day provider report, never a reconstructed exchange rule or intraday path."""
    from re import fullmatch
    date = day.replace("-", "")
    if item.get("HqDate") != date or item.get("ErrorId","0") != "0" or row["state"] != "有成交记录":
        return
    if not all(fullmatch(r"[0-9]{1,10}[.][0-9]{2}", str(item.get(k,""))) for k in ("ZTPrice","DTPrice")):
        return
    upper, lower = Decimal(item["ZTPrice"]), Decimal(item["DTPrice"])
    if upper == lower == 0:
        return dict(issue="上下限原报均为零，不能认定无限价", page=page)
    close, high, low = (Decimal(row[k]) for k in ("close","high","low"))
    if not 0 < lower <= low <= close <= high <= upper or lower >= upper:
        return dict(issue="限价与日线区间冲突", page=page)
    sealed = close == upper
    tags = []
    if sealed:
        tags.extend(["收盘达上限", "一字板" if low == upper else "非一字封板"])
    elif high == upper:
        tags.append("触板未封")
    if close == lower:
        tags.append("收盘达下限")
    result = dict(upper=str(upper), lower=str(lower), page=page, tags=tags)
    if sealed:
        n = str(item.get("EverZTCount",""))
        if not fullmatch("[1-9][0-9]{0,2}", n) or item.get("ZTDate_Recent") != date:
            result["issue"] = "连板天数或最近涨停日与收盘不一致"
        elif row.get("roster_status") != "正常交易" or item.get("TPFlag") != "0":
            result["issue"] = "同日名称、交易资格或停牌标志待核"
        else:
            result["reported"] = int(n)
            tags.append("首板" if n=="1" else n+"板")
    if close == lower and item.get("DTDate_Recent") != date:
        result["issue"] = "最近跌停日与收盘不一致"
    return result


def board_sample(market):
    groups, reasons, industries = Counter(), Counter(), Counter()
    valid, known = 0, []
    for row in market["rows"]:
        record = row.get("limit_observation") or {}
        if record.get("issue"):
            reasons[record["issue"]] += 1
        if not record.get("upper"):
            continue
        valid += 1
        groups.update(record["tags"])
        if "收盘达上限" in record["tags"]:
            industries[row.get("industry") or "归属待核"] += 1
        if record.get("reported"):
            known.append(record["reported"])
    if not valid:
        return None
    return dict(valid=valid, total=len(market["rows"]), groups=dict(groups), reasons=dict(reasons),
                high=max(known,default=None), graded=len(known), industries=dict(industries.most_common()))


def historical(market, sample, windows):
    days, lanes = _lanes(market, sample, windows)
    returns = [[] for _ in days]
    volumes = [[0, 0] for _ in days]
    flags = [Counter() for _ in days]
    lessons_by_name = {}
    from .relay_observation import lessons
    for _, start, bars in lanes:
        lessons(bars,lessons_by_name,len(days))
        for i in range(21, len(bars)):
            k = start+i
            close, qty = bars[i][:2]
            prior, volume = bars[i-1][:2]
            returns[k].append(100*(close/prior-1))
            volumes[k][0] += qty
            volumes[k][1] += volume
            if close < prior and prior == max(t[0] for t in bars[i-20:i]):
                flags[k]["retreat"] += 1
    result = []
    for i in range(21, len(days)):
        v, p = volumes[i]
        frame = dict(day=days[i], volume=100*(v/p-1) if p else None)
        if returns[i]:
            frame.update(_stats(returns[i]), risk_count=flags[i]["retreat"])
        result.append(frame)
        frame["level"], frame["phase"] = describe(result, ("breadth", "middle", "tail"))
    # Single-period observations, no fills, no fee or win-rate assumptions.
    groups = defaultdict(list)
    for a, b in zip(result, result[1:]):
        if a.get("phase") and b.get("middle") is not None:
            groups[a["phase"]].append(b["middle"])
    result[-1]["limits"] = board_sample(market)
    return dict(series=result, lessons=lessons_by_name, studies=by_phase(result, sample), follow=[dict(phase=k, count=len(v), positive=sum(x>0 for x in v),
                                          median=median(v)) for k, v in groups.items()])


def window_metrics(values):
    """Ordered, disjoint gross sample moves in percent. No trade or fee assumptions."""
    gains = [v for v in values if v > 0]
    losses = [-v for v in values if v < 0]
    index = peak = 1.0
    depth = 0.0
    for move in values:
        index *= 1 + move/100
        peak = max(peak, index)
        depth = max(depth, 100*(1-index/peak))
    return dict(positive=len(gains), negative=len(losses), worst=min(values, default=None),
                positive_pct=100*len(gains)/len(values) if values else None,
                sample_drawdown=depth if values else None,
                ratio=(sum(gains)/len(gains))/(sum(losses)/len(losses)) if gains and losses else None)


def by_phase(series, sample):
    """Only mature, disjoint close-to-close observations, grouped by existing definitions."""
    buckets = defaultdict(dict)
    phases = {a["day"]: (a.get("phase"), b["day"]) for a,b in zip(series,series[1:])}
    for stock in sample.get("rows", []):
        for r in stock.get("review", []):
            phase, end = phases.get(r["day"], (None,None))
            if not phase or end != r["next_day"] or r.get("change") is None:
                continue
            for label, field in (("规则","rules"),("战法","plays")):
                for item in r.get("study",{}).get(field,[]):
                    if item["hit"] is not True:
                        continue
                    key = phase,label,item["name"]
                    identity = r["day"], stock["entity"]
                    _check(identity not in buckets[key] or buckets[key][identity] == (end,r["change"]),
                           "同股同日结果冲突")
                    buckets[key][identity] = end,r["change"]
    output = []
    for (phase,label,name), observations in sorted(buckets.items()):
        grouped = defaultdict(list)
        for (day,_), (end,move) in observations.items():
            grouped[day,end].append(move)
        stop = ""
        values = []
        for (day,end), moves in sorted(grouped.items()):
            if day > stop:
                values.append(sum(moves)/len(moves))
                stop = end
        output.append(dict(phase=phase, category=label, name=name, count=len(values), records=len(observations),
                           **window_metrics(values)))
    return output


def members(market, sample, windows, day, group, query, start):
    board = group.startswith("board/") and day == market["day"]
    days, lanes = _lanes(market, sample, windows, minimum=2 if board else 22)
    _check(day in days[21:] and (board or group in ("up", "down", "flat", "risk")) and len(query)<=32
           and 0 <= start <= 100000, "筛选条件不符")
    pos = days.index(day)
    names = {r["code"]: r for r in market["rows"]}
    rows = []
    if board:
        selected = [r for r in market["rows"] if group[6:] in r.get("limit_observation",{}).get("tags",[])
                    and query.casefold() in (r["code"]+r["name"]+(r.get("industry") or "")).casefold()]
        page = selected[start:start+15]
        need = {r["code"] for r in page}
        data = {c: b for c,_,b in lanes if c in need}
        for r in page:
            bars = data.get(r["code"], [])[-20:]
            if bars and Decimal(str(bars[-1][0])) != Decimal(r["close"]):
                bars = []
            if not bars:
                bars = [(float(r["close"]), r["shares"], float(r["high"]), float(r["opening"]), float(r["low"]))]
            rows.append(dict(code=r["code"], name=r["name"], price=r["close"], sector=r.get("industry"),
                             observation=r["limit_observation"], turnover=r.get("extra",{}).get("turnover_pct"),
                             risk=r.get("st"), status=r.get("roster_status"), amount=r["wan"],
                             bars=[[d,o,h,l,c] for d,(c,_,h,o,l) in zip(days[-len(bars):],bars)]))
        return dict(count=len(selected), rows=rows, day=day, generation=market.get("generation"))
    for code, offset, bars in lanes:
        i = pos-offset
        if i<21:
            continue
        meta = names.get(code, {})
        if query and query.casefold() not in (code+meta.get("name", "")+(meta.get("industry") or "")).casefold():
            continue
        close, prior = bars[i][0], bars[i-1][0]
        if group == "risk":
            if close>=prior or prior != max(t[0] for t in bars[i-20:i]):
                continue
        elif group != ("up" if close>prior else "down" if close<prior else "flat"):
            continue
        row = dict(code=code, name=meta.get("name"), sector=meta.get("industry"), price=close,
                   change=100*(close/prior-1), prior=prior)
        if start <= len(rows) < start+15:
            row["bars"] = [[days[j+offset], o, h, low, c] for j,(c, _, h, o, low)
                           in enumerate(bars[:i+1]) if j>i-20]
        rows.append(row)
    return dict(count=len(rows), rows=rows[start:start+15], day=day, generation=market.get("generation"))


def formal(day, previous, run):
    m = day["market"]
    result = dict(day=m["trade_date"], batch=run["batch_id"], mode=run["mode"], at=run["as_of"],
                  volume=m.get("volume_change_pct"), **m.get("distribution", {}))
    if not day["timed"] or not (m["complete"] or run.get("_cycle_scope") is True):
        return result
    rows = day["rows"]
    absences = {r["entity_id"]: r["reason"] for r in run.get("excluded", [])} if run.get("_cycle_scope") else {}
    tiers, excluded, prior = defaultdict(list), Counter(), defaultdict(list)
    for key, row in rows.items():
        bar = row.get("bar") or {}
        state = limit_result(bar)
        if state == "收盘涨停":
            n = day["streaks"].get(key)
            if n:
                tiers[str(n)].append(key)
            if all(bar.get(k) for k in ("low","open","high","close")):
                tiers["一字板" if Decimal(bar["low"]) == Decimal(bar["upper_limit"]) else "非一字封板"].append(key)
        elif state == "触板未封":
            tiers["触板未封"].append(key)
        if bar.get("lower_limit") and bar.get("close") and Decimal(bar["lower_limit"]) == Decimal(bar["close"]):
            tiers["跌停"].append(key)
    if any("梯队待核" in note for note in m.get("facts", ())):
        result["conflict"] = True
        return result
    if previous.get("timed") and previous.get("sealed_ids") is not None:
        for key in sorted(previous["sealed_ids"]):
            n = previous["streaks"].get(key)
            row = rows.get(key) or {}
            bar = row.get("bar") or {}
            why = ("前日梯队待核" if not n else absences.get(key, "缺当日报价或移出名册") if not row else
                   "停牌" if row.get("suspended") is True or bar.get("suspended") is True else
                   "无价格限制" if bar.get("no_price_limit") else
                   "身份、来源或前收不可比" if key not in day["linked"] else
                   "限价缺证" if not limit_result(bar) else None)
            if why:
                excluded[why] += 1
                continue
            advanced = limit_result(bar) == "收盘涨停"
            prior[n].append(advanced)
            tiers[str(n)+("进级" if advanced else "断板")].append(key)
        result["excluded"] = dict(excluded)
        result["mother"] = len(previous["sealed_ids"])
        result["rates"] = {str(n): dict(total=len(v), promoted=sum(v), rate=100*sum(v)/len(v)) for n,v in prior.items()}
    result.update(height=m.get("height"), sealed=m.get("sealed"), down_limit=m.get("down_limit"),
                  opened=m.get("opened"), groups=dict(tiers))
    if not m["complete"]:
        result["excluded_today"] = dict(Counter(absences.values()))
    keys = {k for group in tiers.values() for k in group}
    result["stocks"] = {k: dict(name=rows[k].get("name"), price=str(rows[k]["price"]),
                             sector=rows[k].get("sector"), status=rows[k].get("status"),
                             risk=rows[k].get("risk", []), reasons=rows[k].get("reasons", [])) for k in keys}
    return result
