"""Current research on saved bars. No access to signals, orders or delivery."""
from collections import defaultdict
from datetime import datetime
from fractions import Fraction
from hashlib import sha256
import json

from . import daily_patterns as dp, ths
from .closing_rows import _dated_rows
from .collection_state import decode, private_read
from .facts import _check
from tools.verify_daily import CHINA


def load_receipt(meta, raw, now):
    ids = meta.get("entities") or [meta["entity"]]
    end = meta.get("end") or meta["trade_date"]
    start = meta.get("start", end)
    url, query = ths.request("daily", ids, end, start=start, batch=True)
    at = datetime.fromisoformat(meta["received_at"])
    _check(at.utcoffset() is not None and at <= now and meta["url"] == url
           and meta["query"] == query and sha256(raw).hexdigest() == meta["raw_sha256"],
           "原件、请求或实收时间不符")
    packet = ths.parse("daily", ids, end, meta["http_status"], decode(raw), at,
                       start=start, batch=True)
    for item in packet["items"]:
        _check(item["trade_date"] < at.astimezone(CHINA).date().isoformat(),
               "只接受实收日前的历史日线")
    return packet["items"]


def predicates(bars):
    # The original price/volume expressions on observed bars, without claiming
    # continuity, an applicable previous close or a corporate action history.
    result = []
    for n, name, fn, volume in (
            (7, "N字反转", dp._n_shape, 4),
            (16, "箱体收盘突破", dp._box, 0),
            (60, "均线粘合突破", lambda b: dp._result("均线粘合突破", *dp._averages(b)[1:]), 0),
            (61, "倍量过左峰", lambda b: dp._result("倍量过左峰", *dp._left_peak(b)), 2),
            (80, "老鸭头再金叉", dp._duck, 80)):
        window = bars[-n:]
        if len(window) < n or not all(window):
            r = dp._result(name, None, f"缺 {n} 根完整价格")
        elif volume and not all(x["volume"] for x in window[-volume:]):
            r = dp._result(name, None, "成交量不全")
        else:
            r = fn(window)
        result.append(r)
    return result


def analyze(items, day, peer=None):
    bars = []
    for x in items:
        bar = {k: dp._positive(x[k+"_cny"]) for k in ("open", "high", "low")}
        bar.update(close=dp._positive(x["close_cny_unadjusted"]), volume=dp._number(x["volume_shares"]))
        bars.append(None if None in (bar["low"], bar["high"], bar["open"], bar["close"]) else bar)
    last = items[-1]
    risks = []
    if last["trade_date"] != day:
        risks.append("缺本批末日，未纳入末日筛选")
    if not bars[-1] or not bars[-1]["volume"]:
        risks.append("末日价量不足")
    check = "无可用同日原页"
    if peer and last["trade_date"] == day:
        same = all(peer[k] == last[k] for k in ("open_cny","high_cny","low_cny","close_cny_unadjusted"))
        if not same:
            risks.append("两源四价不一致")
        check = "四价" + ("一致" if same else "不一致")
        check += "，股数" + ("一致" if last["volume_shares"] == peer["auction_shares"] else "待核")
        if last["volume_shares"] is not None:
            check += f'（差 {last["volume_shares"]-peer["auction_shares"]:+} 股）'
        if last["amount_cny"] is not None:
            check += f'，扶摇金额减通达信显示万元折元 {last["amount_cny"]-peer["auction_wan"]*10000:+.2f} 元'
    rules = predicates(bars)
    hits = [r["name"] for r in rules if r["hit"]]
    state = "待核" if risks else "命中" if hits else "缺证" if any(r["hit"] is None for r in rules) else "未命中"
    review = []
    for i in range(max(0,len(bars)-11),len(bars)-1):
        old = predicates(bars[:i+1])
        names = [r["name"] for r in old if r["hit"]]
        move = None
        if bars[i] and bars[i+1]:
            move = round(float(100*(bars[i+1]["close"]/bars[i]["close"]-1)), 3)
        review.append(dict(day=items[i]["trade_date"], hits=names, next_day=items[i+1]["trade_date"],
                           change=move, rules=old, known=sum(r["hit"] is not None for r in old)))
    metrics = {}
    for n in (5,10,20,60):
        if len(bars)>=n and all(bars[-n:]):
            metrics[f"MA{n}"] = round(float(dp._mean(bars[-n:], "close")), 3)
    if len(bars) >= 20 and all(bars[-20:]):
        metrics["近20根高点回撤%"] = round(float(100*(1-bars[-1]["close"]/dp._high(bars[-20:]))), 2)
    return dict(entity=last["entity_id"], count=len(items), start=items[0]["trade_date"],
                last=last, rules=rules, hits=hits, state=state, risks=risks, comparison=check,
                metrics=metrics, review=review, closes=[str(x["close_cny_unadjusted"]) for x in items])


def build(spec, now, *, charts=False, market=None):
    groups = defaultdict(dict)
    sources = []
    for info, path in spec["receipts"]:
        meta = decode(private_read(info))
        items = load_receipt(meta, private_read(path), now)
        sources.append(dict(source="同花顺扶摇", received=meta["received_at"], sha256=meta["raw_sha256"],
                            count=len(items), query=meta["query"]))
        for x in items:
            group = groups[x["entity_id"]]
            _check(x["trade_date"] not in group, "同股同日重复")
            group[x["trade_date"]] = x
    day = max(d for g in groups.values() for d in g)
    peers = {}
    fields = {}
    shanghai = None
    if market and market.get("day") == day:
        from decimal import Decimal
        fields = {r["code"][-2:]+":stock:"+r["code"][:6]: r["extra"]
                  for r in market["rows"] if r.get("extra")}
        for index in market["indexes"]:
            if index["code"] == "000001.SH":
                shanghai = index["series"]
                sources.append(dict(source="扶摇上证指数", received=index["received"], sha256=index["digest"]))
        if not spec.get("tdx"):
            used = set()
            for r in market["rows"]:
                code = r["code"]
                key = code[-2:]+":stock:"+code[:6]
                if key not in groups or r["state"] != "有成交记录":
                    continue
                peers[key] = dict(open_cny=Decimal(r["opening"]), high_cny=Decimal(r["high"]),
                                  low_cny=Decimal(r["low"]), close_cny_unadjusted=Decimal(r["close"]),
                                  auction_shares=r["shares"], auction_wan=Decimal(r["wan"]))
                used.add(r["page"])
            for page in sorted(used):
                sources.append(dict(source=f"通达信行情页 {page}", received=None, sha256=market["pages"][page-1]))
    for path in spec.get("tdx", []):
        raw = private_read(path)
        source = dict(source="通达信 TQ", received=None, sha256=sha256(raw).hexdigest())
        try:
            ids = [k[-2:]+":stock:"+k[:6] for k in decode(raw)["result"]["Value"]]
            table = _dated_rows(raw, "tdx-tq-day", day, ids)
            source["matched"] = sorted(groups.keys() & table.keys())
            for k in source["matched"]:
                _check(k not in peers, "重复对照")
                peers[k] = table[k]
        except (ValueError, KeyError, TypeError):
            source["error"] = "原页校验未通过"
        sources.append(source)
    rows = [analyze([g[d] for d in sorted(g)],day,peers.get(key)) for key,g in groups.items()]
    if spec.get("names"):
        raw = private_read(spec["names"])
        names = {x["Code"]:x["Name"] for x in decode(raw)["result"]["Value"]}
        for row in rows:
            key = row["entity"]
            row["name"] = names.get(key[-6:]+"."+key[:2], "")
        sources.append(dict(source="通达信简称", received=None, sha256=sha256(raw).hexdigest()))
    result = dict(mode="current_research", day=day, sources=sources, rows=rows)
    result["batch"] = sha256(json.dumps(result,sort_keys=True,default=str).encode()).hexdigest()[:16]
    if charts:
        from .history_workspace import components, industries
        industries(rows, spec.get("industry_pages") or [], sources)
        for row in rows:
            group = groups[row["entity"]]
            items = [group[d] for d in sorted(group)]
            row["points"] = chart_points(items)
            extra = fields.get(row["entity"]) if items[-1]["trade_date"] == day else None
            row["extra"] = extra
            row["study"] = study_fields(items, shanghai, extra)
            row["pool_checks"] = components(items, extra)
            for i, review in enumerate(row["review"], len(items)-len(row["review"])-1):
                review_fields(review, items[:i+1], shanghai)
        from .pools import research_pool_requirements
        from .research_rules import missing_extensions
        result["pool_requirements"] = research_pool_requirements()
        result["missing_extensions"] = missing_extensions()
    result["created"] = now.isoformat()
    return result


def review_fields(review, items, shanghai):
    from .history_workspace import components
    review["pool_checks"] = components(items)
    review["drawdown"] = (round(float(100*(1-dp._positive(items[-1]["close_cny_unadjusted"]) /
        max(dp._positive(x["high_cny"]) for x in items[-20:]))), 2)
        if len(items) >= 20 and dp._positive(items[-1]["close_cny_unadjusted"]) and
        all(dp._positive(x["high_cny"]) for x in items[-20:]) else None)
    review["study"] = study_fields(items, shanghai)


def study_fields(items, shanghai=None, extra=None):
    from decimal import Decimal
    turnover = Decimal(extra["turnover_pct"]) if extra else None
    from .research_rules import current_observations
    from .strategy import research_components
    bars = []
    for x in items:
        bar = {k: dp._positive(x[k+"_cny"]) for k in ("open", "high", "low")}
        bar["close"] = dp._positive(x["close_cny_unadjusted"])
        if None in bar.values():
            bars.clear()
            continue
        bar.update(volume=x["volume_shares"], amount=x["amount_cny"], trade_date=x["trade_date"])
        bars.append(bar)
    rules, plays = current_observations(bars, items[-1]["trade_date"], shanghai=shanghai, turnover=turnover)
    return dict(rules=rules, plays=plays, families=research_components(bars, turnover=turnover))


def chart_points(items):
    """Use adjacent observed closes only. Never infer an applicable reference."""
    points = []
    closes = []
    for item in items:
        close = item["close_cny_unadjusted"]
        previous = closes[-1] if closes else None
        point = dict(time=item["trade_date"], open=item["open_cny"], high=item["high_cny"],
                     low=item["low_cny"], close=close, volume=item["volume_shares"],
                     amount=item["amount_cny"], source="同花顺扶摇", source_time=item["source_time"],
                     received_time=item["received_time"], previous=previous, change=None, pct=None, pct_display=None)
        point["complete"] = all(point[field] is not None for field in ("open","high","low","close"))
        if previous and close is not None:
            point["change"] = close - previous
            # Keep the review field and round the display directly from raw closes.
            ratio = 100 * (Fraction(close) / Fraction(previous) - 1)
            point["pct"] = round(float(ratio), 3)
            cents = int(abs(ratio) * 100 + Fraction(1, 2))
            sign = "-" if ratio < 0 and cents else ""
            point["pct_display"] = f"{sign}{cents // 100}.{cents % 100:02d}"
        closes.append(close)
        for n in (5, 10, 20):
            point[f"ma{n}"] = (round(float(sum(closes[-n:]) / n), 3)
                               if len(closes) >= n and None not in closes[-n:] else None)
        points.append(point)
    return points


def projection(spec, *, market=None):
    result = build(decode(private_read(spec)), datetime.now(CHINA), charts=True, market=market)
    for source in result["sources"]:
        source.pop("query", None)
    from .history_features import diagnostics, followup
    from .research_validation import coverage, evidence
    for row in result["rows"]:
        row["diagnostics"] = diagnostics(row["points"], (row["extra"] or {}).get("turnover_pct"))
        index = next((i["series"] for i in (market or {}).get("indexes", []) if i["code"] == "000001.SH"), [])
        for review in row["review"]:
            review["followup"] = followup(row["points"], index, review["day"])
        row["validation"] = dict(windows=coverage(row["review"]),
                                  unique=evidence(row["diagnostics"]["comparisons"]))
        del row["closes"]
    return json.loads(json.dumps(result, default=str, allow_nan=False))


def export(spec, destination):
    from .history_view import render
    result = build(decode(private_read(spec.absolute().parent.resolve() / spec.name)), datetime.now(CHINA))
    html = render(result)
    destination.mkdir(mode=0o700)
    (destination/"review.json").write_text(json.dumps(result,ensure_ascii=False,default=str,indent=2))
    (destination/"index.html").write_text(html,encoding="utf-8")
    for row in result["rows"]:
        print(row["entity"],row["count"],row["state"],row["hits"],row["comparison"])
    print(result["batch"], destination/"index.html")
