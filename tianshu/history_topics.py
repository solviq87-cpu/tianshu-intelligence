"""Local historical topic observations. Never certify an intraday event or a signal."""
from collections import Counter, defaultdict
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from . import ths_signals as signals
from .collection_state import runtime, decode, private_read, _replace
from .facts import _check, _fingerprint, _canonical
from .market_cycle import _lanes

KINDS = {"limit-up-pool":"涨停专题", "limit-break-pool":"开板未封专题", "limit-down-pool":"跌停专题"}


def map_receipt(receipt, now):
    kind, args, data = (receipt[k] for k in ("kind","args","data"))
    at = parse_timestamp(receipt["at"])
    _check(kind in KINDS and receipt["status"]==200 and receipt["code"]==0 and
           parse_timestamp(receipt["started"]) <= at <= now and re.fullmatch("[a-f0-9]{64}",receipt["digest"]),
           "历史专题回执时间或来源不符")
    q = signals.request(kind, args)
    day = signals._midnight(q["date_ms"])
    _check(day < at.astimezone(CHINA).date().isoformat(), "只收历史日")
    raw = signals._records(data["item"])
    page = signals._page(kind,q,data,len(raw))
    _check(page["single_page"], "历史专题分页未齐")
    ready = signals._stamp(data["timestamp"], at)
    _check(ready and ready.astimezone(CHINA).date().isoformat()>=day, "来源日期异常")
    rows, rejected = {}, Counter()
    for entry in raw:
        if not entry.get("thscode"):
            rejected["证券代码缺失"] += 1
            continue
        try:
            x = signals._pool(kind,entry,day,ready)
        except (KeyError,ValueError,TypeError,ArithmeticError):
            rejected["时间、身份或数值未通过"] += 1
            continue
        key = x.pop("entity_id")
        code = key[-6:]+"."+key[:2]
        _check(code not in rows, "专题内证券重复")
        rows[code] = x
    return dict(day=day,kind=kind,received=receipt["at"],ready=ready.isoformat(),
                digest=receipt["digest"],total=len(raw),rejected=dict(rejected),rows=rows)


def directory(db):
    return runtime(Path(db))/(Path(db).name+".board-history.json")


def publish(db, receipts, now):
    target = directory(db)
    book = read(target) if target.exists() else {}
    for r in receipts:
        page = map_receipt(r,now)
        batch = book.setdefault(page["day"],{})
        prev = batch.setdefault(page["kind"],page)
        _check(prev==page,"同日专题版本冲突，保留原版")
    _replace(target,_canonical(dict(data=book,check=_fingerprint(book))).encode())


def read(path):
    packet = decode(private_read(path))
    _check(packet["check"]==_fingerprint(packet["data"]), "专题摘要不符")
    return packet["data"]


def attach(market,sample,windows,book):
    days, lanes = _lanes(market,sample,windows,minimum=2)
    names = {r["code"]:r for r in market["rows"]}
    wanted = {c for batch in book.values() for p in batch.values() for c in p["rows"]}
    quotes = {c:(i,b) for c,i,b in lanes if c in wanted}
    evidence = {}
    for frame in market["cycle"]["series"]:
        date = frame["day"]
        if date not in book:
            continue
        i = days.index(date)
        batch = book[date]
        groups, counts = defaultdict(list), {}
        for kind, page in batch.items():
            _check(date==page["day"] and kind==page["kind"] and kind in KINDS, "跨日专题")
            label = KINDS[kind]
            counts[label] = dict(total=page["total"],valid=len(page["rows"]),received=page["received"],
                                 rejected=page["rejected"],ready=page["ready"])
            groups[label] = list(page["rows"])
        up = batch.get("limit-up-pool",{}).get("rows",{})
        for code, r in up.items():
            n = r["streak"]
            groups["专题首板" if n==1 else f"专题{n}板"].append(code)
            if r.get("reported_opens"):
                groups["原报有开板次数且收盘涨停"].append(code)
        point = dict(counts=counts,high=max((x["streak"] for x in up.values()),default=None))
        if i and "limit-up-pool" in batch and "limit-up-pool" in book.get(days[i-1],{}):
            mother = book[days[i-1]]["limit-up-pool"]
            same = Counter()
            for code,x in up.items():
                old = mother["rows"].get(code)
                if old and old["name"]==x["name"] and old["streak"]+1==x["streak"]:
                    same[str(old["streak"])] += 1
            if not mother["rejected"] and not batch["limit-up-pool"]["rejected"]:
                point["continued"] = dict(same)
            excluded, candidates = Counter(),defaultdict(list)
            for code, old in mother["rows"].items():
                level = old["streak"]
                row = names.get(code,{})
                obs = row.get("limit_observation") or {}
                offset,bars = quotes.get(code,(0,[]))
                j = i-offset
                new = up.get(code)
                reason = None
                if date!=market["day"]:
                    reason = "缺逐日交易资格与有效限价"
                elif row.get("roster_status")!="正常交易":
                    reason = row.get("roster_status") or "缺名册"
                elif not obs.get("upper"):
                    reason = "限价或适用制度待核"
                elif row.get("name") != old["name"] or (new and new["name"] != old["name"]):
                    reason = "名称不一致"
                elif j<1 or j>=len(bars) or Decimal(str(bars[j-1][0]))!=Decimal(old["price_cny"]):
                    reason = "前日收盘不可比"
                elif Decimal(row.get("prior_hint",{}).get("value","0"))!=Decimal(old["price_cny"]):
                    reason = "快照前收缺失或不符"
                elif bool(new)!=("收盘达上限" in obs["tags"]) or (new and (
                        new["streak"]!=level+1 or obs.get("reported")!=level+1
                        or Decimal(new["price_cny"])!=Decimal(row["close"]))):
                    reason = "价格或连板天数冲突"
                if reason:
                    excluded[reason]+=1
                    continue
                candidates[level].append(bool(new))
                groups[f"昨{level}板"+("延续" if new else "未延续")].append(code)
            point.update(mother=mother["total"],excluded=dict(excluded),prior_rejected=mother["rejected"],
                         rates={str(n):dict(promoted=sum(v),total=len(v),pct=100*sum(v)/len(v))
                                for n,v in candidates.items()})
        if not point.get("rates") and point.get("continued") is not None:
            for code,x in up.items():
                old = mother["rows"].get(code)
                if old and old["name"]==x["name"] and old["streak"]+1==x["streak"]:
                    groups[f"同源昨{old['streak']}板延续"].append(code)
        point["groups"] = {k:len(v) for k,v in groups.items()}
        frame["topics"] = point
        evidence[date] = dict(groups)
    windows.topics = (book, evidence, quotes, days)
    market["cycle"]["relay_follow"] = relay_follow(market["cycle"]["series"], book, quotes, days, names)


def relay_follow(series, book, quotes, days, names):
    """Descriptive next close by original reported tier. Keep failures in the denominator."""
    grouped = defaultdict(dict)
    for t in series:
        day = t["day"]
        if day not in book or day==days[-1] or not t.get("phase"):
            continue
        i = days.index(day)
        for code,item in book[day].get("limit-up-pool",{}).get("rows",{}).items():
            level = item["streak"]
            entry = grouped[t["phase"],level].setdefault(day, [0,[]])
            entry[0] += 1
            offset,bars = quotes.get(code,(0,[]))
            j=i-offset
            if (not 0<=j<len(bars)-1 or item["name"]!=names.get(code,{}).get("name")
                    or Decimal(str(bars[j][0]))!=Decimal(item["price_cny"])):
                continue
            entry[1].append(100*(bars[j+1][0]/bars[j][0]-1))
    rows=[]
    for (phase,level), samples in sorted(grouped.items()):
        last = ""
        changes = []
        for day,(_,values) in sorted(samples.items()):
            if day>last and values:
                last = days[days.index(day)+1]
                changes.append(sum(values)/len(values))
        rows.append(dict(phase=phase,level=level,total=sum(a for a,_ in samples.values()),
                         aligned=sum(len(b) for _,b in samples.values()), windows=len(changes),
                         positive=sum(v>0 for v in changes), worst=min(changes,default=None)))
    return rows


class Windows(dict):
    topics = None


def details(market, windows, date, group, query, start):
    _check(windows.topics and 0<=start<=100000 and len(query)<=32,"历史专题不可用")
    book,evidence,quotes,days = windows.topics
    _check(date in evidence and group in evidence[date],"不在当日名单")
    pos = days.index(date)
    meta = {r["code"]:r for r in market["rows"]}
    rows = []
    for code in evidence[date][group]:
        candidate = meta.get(code,{})
        sector = candidate.get("industry")
        records = [dict(v["rows"][code], label=KINDS[k], received=v["received"]) for k,v in book[date].items()
                   if code in v["rows"]]
        old = book.get(days[pos-1],{}).get("limit-up-pool",{}).get("rows",{}).get(code) if pos else None
        if not records and not old:
            continue
        info = records[0] if records else old
        if query and query.casefold() not in (code+info["name"]+(sector or "")).casefold():
            continue
        offset,bars = quotes.get(code,(0,[]))
        i = pos-offset
        match = candidate.get("name")==info["name"]
        price = info["price_cny"] if records else candidate.get("close")
        warnings = []
        if not match:
            warnings.append("同码名称缺失或不一致，暂停关联行业与日线")
        if not 0<=i<len(bars) or Decimal(str(bars[i][0])) != Decimal(price):
            warnings.append("同日 K 线缺失或收盘不符")
        if len(records)>1:
            warnings.append("当日专题名单重叠，须复核")
        line = [] if warnings else [[days[j+offset],o,h,l,c] for j,(c,_,h,o,l)
                                    in enumerate(bars[:i+1]) if j>i-20]
        if date==market["day"] and candidate.get("limit_observation",{}).get("issue"):
            warnings.append(candidate["limit_observation"]["issue"])
        rows.append(dict(code=code,name=info["name"],price=str(price),sector=sector if match else None,
                         bars=line,warnings=warnings,provider=records,prior_streak=old and old["streak"],
                         st=info.get("is_st"),risk=candidate.get("st") if date==market["day"] else None))
    import json
    return json.loads(json.dumps(dict(count=len(rows),day=date,rows=rows[start:start+15],
                                      generation=market.get("generation")),default=str,allow_nan=False))
