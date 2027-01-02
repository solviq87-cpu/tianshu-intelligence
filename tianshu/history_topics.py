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
from .market_cycle import _lanes, window_metrics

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
    import fcntl
    import os
    fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return _append(target, receipts, now)
    finally:
        os.close(fd)


def _append(target, receipts, now):
    book = read(target) if target.exists() else {}
    added = 0
    for r in receipts:
        page = map_receipt(r,now)
        batch = book.setdefault(page["day"],{})
        added += int(page["kind"] not in batch)
        prev = batch.setdefault(page["kind"],page)
        _check(prev==page,"同日专题版本冲突，保留原版")
    if added:
        _replace(target,_canonical(dict(data=book,check=_fingerprint(book))).encode())
    return added


def read(path):
    packet = decode(private_read(path))
    _check(packet["check"]==_fingerprint(packet["data"]), "专题摘要不符")
    return packet["data"]


def themes(up, groups, names, windows, quotes, day, index, previous, partial):
    """Exact attribution labels, never infer constituent membership or aggregate flows."""
    from .collection_state import _RECORD
    from .pool_receipt import sector_roles
    tags, amounts = defaultdict(set), {}
    for code, row in up.items():
        for tag in re.split(r"[+＋]",row.get("vendor_reason","")):
            tag = tag.strip()
            if tag and tag not in ("未知","其他","暂无","-","无"):
                tags[tag].add(code)
        offset,bars = quotes.get(code,(0,[]))
        i = index-offset
        if code not in windows or names.get(code,{}).get("name")!=row["name"] or not 0<=i<len(bars):
            continue
        if Decimal(str(bars[i][0])) != Decimal(row["price_cny"]):
            continue
        raw = windows[code][0]
        bar = _RECORD.unpack_from(raw,i*_RECORD.size)
        if bar[0]==int(day.replace("-","")) and bar[5]>0:
            amounts[code] = round(bar[5],2)
    trace, roles = {},defaultdict(list)
    for label,codes in sorted(tags.items(),key=lambda t:(-len(t[1]),t[0])):
        if len(codes)<2:
            continue
        old = previous.get(label)
        theme = dict(name=label,count=len(codes),days=1+(old["days"] if old else 0),
                     first=old["first"] if old else day, leader=None, center=None,
                     before=old["count"] if old else None)
        trace[label] = theme
        groups["归因 · "+label] = sorted(codes)
        if partial or not codes<=amounts.keys():
            theme["gap"]="缺代码、同名同价或同口径成交额"
            continue
        ranking = sector_roles((c,label,up[c]["streak"],Decimal(str(amounts[c]))) for c in codes)
        for c,(role,height,n) in ranking.items():
            if not role:
                continue
            if role=="龙头":
                theme["leader"]=c
                if old and old.get("leader") and old["leader"]!=c:
                    theme["changed"]=old["leader"]
            if role=="中军":
                theme["center"]=c
            roles[c].append(dict(name=label,role=role,amount=amounts[c],height=height,count=n))
        if not theme["leader"]:
            theme["gap"]="排序并列，角色待核"
    return trace, roles


def transitions(book, days, i, groups):
    """Two dated observations. A label change does not prove a tradable signal."""
    if i<=0:
        return
    yesterday, today = book.get(days[i-1],{}),book[days[i]]
    for old,new,label in (("limit-break-pool","limit-up-pool","昨开板未封，今涨停"),
                          ("limit-up-pool","limit-break-pool","昨涨停，今开板未封"),
                          ("limit-up-pool","limit-down-pool","昨涨停，今跌停")):
        before=yesterday.get(old,{}).get("rows",{})
        for c,r in today.get(new,{}).get("rows",{}).items():
            if c in before and r["name"]==before[c]["name"]:
                groups[label].append(c)


def attach(market,sample,windows,book):
    days, lanes = _lanes(market,sample,windows,minimum=2)
    names = {r["code"]:r for r in market["rows"]}
    wanted = {c for batch in book.values() for p in batch.values() for c in p["rows"]}
    wanted.update(c for c,row in names.items()
                  if "触板未封" in (row.get("limit_observation") or {}).get("tags",[]))
    quotes = {c:(i,b) for c,i,b in lanes if c in wanted}
    evidence, daily_roles, tracks = {}, {}, {}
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
        for code, r in up.items():
            if r.get("reported_opens") is None:
                groups["涨停原报开板次数待核"].append(code)
            elif r["reported_opens"]==0:
                groups["涨停原报零次开板"].append(code)
        broken = batch.get("limit-break-pool",{}).get("rows",{})
        overlap = set(broken)&set(up)
        if overlap:
            groups["专题名单冲突"].extend(sorted(overlap))
        if date==market["day"]:
            for code,row in names.items():
                if "触板未封" in (row.get("limit_observation") or {}).get("tags",[]) and code not in broken and code not in up:
                    groups["仅日线触板未封"].append(code)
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
                elif obs.get("day")!=date or not obs.get("trading") or obs.get("issue"):
                    reason = obs.get("issue") or "停牌标志或限价日期待核"
                elif not obs.get("upper"):
                    reason = "限价或适用制度待核"
                elif row.get("name") != old["name"] or (new and new["name"] != old["name"]):
                    reason = "名称不一致"
                elif j<1 or j>=len(bars) or Decimal(str(bars[j-1][0]))!=Decimal(old["price_cny"]):
                    reason = "前日收盘不可比"
                elif Decimal(row.get("prior_hint",{}).get("value","0"))!=Decimal(old["price_cny"]):
                    reason = "快照前收缺失或不符"
                elif (Decimal(str(bars[j][0]))!=Decimal(row["close"]) or bars[j][1]<=0
                      or not Decimal(obs["lower"])<=Decimal(row["close"])<=Decimal(obs["upper"])
                      or (Decimal(row["close"])==Decimal(obs["upper"]))!=bool(new)):
                    reason = "当日日线、限价或专题不一致"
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
        transitions(book,days,i,groups)
        tracks[date],daily_roles[date] = themes(up,groups,names,windows,quotes,date,i,
                                               tracks.get(days[i-1],{}),
                                               bool(batch.get("limit-up-pool",{}).get("rejected")))
        point["themes"] = list(tracks[date].values())
        if date == market["day"]:
            plan = defaultdict(set)
            for c, x in up.items():
                row = names.get(c,{})
                obs = row.get("limit_observation") or {}
                if (x["is_st"] or x["is_new"] or row.get("st") is not False
                        or row.get("roster_status")!="正常交易" or row.get("name")!=x["name"]
                        or x["streak"]!=obs.get("reported") or Decimal(row["close"])!=Decimal(x["price_cny"])):
                    plan["排除与风险复核"].add(c)
                    continue
                if x["streak"] in (1,2):
                    plan["一进二观察" if x["streak"]==1 else "二进三观察"].add(c)
                for role in daily_roles[date].get(c,[]):
                    if role["role"] in ("龙头","中军"):
                        plan[role["role"]+"观察"].add(c)
            for label,codes in plan.items():
                groups[label] = sorted(codes)
            point["plan"] = {k:len(v) for k,v in plan.items()}
        point["groups"] = {k:len(v) for k,v in groups.items()}
        frame["topics"] = point
        if date == market["day"] and "limit-up-pool" in batch:
            from .relay_observation import screen
            market["relay_review"] = screen(market,frame,groups,names,up,quotes,daily_roles[date],
                                             tracks[date],batch["limit-up-pool"]["received"])
        evidence[date] = dict(groups)
    from .board_lessons import compare
    market["cycle"]["board_lessons"] = compare(book, quotes, days, names, daily_roles)
    windows.topics = (book, evidence, quotes, days, daily_roles)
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
                         **window_metrics(changes)))
    return rows


class Windows(dict):
    topics = None


def select_rows(rows, order, where):
    def rank(x):
        tags={v["role"] for v in x["roles"]}
        return 0 if "龙头" in tags else 1 if "中军" in tags else 2 if tags else 3
    def descending(v):
        return (v is None,-v if v is not None else 0)
    def caution(x):
        return bool(x["warnings"] or x["risk"] or x["st"])
    choices={"全部":lambda x:True, "龙头":lambda x:rank(x)==0, "中军":lambda x:any(v["role"]=="中军" for v in x["roles"]),
             "前排":lambda x:any(v["role"] in ("龙头","龙二") for v in x["roles"]),
             "跟风":lambda x:any(v["role"]=="跟风" for v in x["roles"]), "其他角色":lambda x:rank(x)==2, "角色待核":lambda x:rank(x)==3,
             "曾开板":lambda x:(x["opens"] or 0)>0, "零次开板":lambda x:x["opens"]==0,
             "开板待核":lambda x:x["opens"] is None, "风险复核":caution}
    sorts={"梯队优先":lambda x:(caution(x),rank(x),descending(x["level"]),descending(x["ratio"])),
           "板数":lambda x:descending(x["level"]), "封单占比":lambda x:descending(x["ratio"]),
           "开板次数":lambda x:descending(x["opens"]), "行业":lambda x:(not x["sector"],x["sector"] or "",rank(x)),
           "代码":lambda x:x["code"]}
    _check(order in sorts and where in choices,"未知排序或筛选")
    return sorted(filter(choices[where],rows),key=lambda x:(sorts[order](x),x["code"]))


def details(market, windows, date, group, query, start, order="梯队优先", where="全部"):
    _check(windows.topics and 0<=start<=100000 and len(query)<=32,"历史专题不可用")
    book,evidence,quotes,days,roles = windows.topics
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
        daily_only = group=="仅日线触板未封" and date==market["day"]
        if not records and not old and not daily_only:
            continue
        info = candidate if daily_only else records[0] if records else old
        if query and query.casefold() not in (code+info["name"]+(sector or "")+info.get("vendor_reason","")).casefold():
            continue
        offset,bars = quotes.get(code,(0,[]))
        i = pos-offset
        match = candidate.get("name")==info["name"]
        price = info["price_cny"] if records else candidate.get("close")
        warnings = []
        if daily_only:
            warnings.append("仅同日通达信限价与日线，缺开板未封专题，不能还原封板轨迹")
        if not match:
            warnings.append("同码名称缺失或不一致，暂停关联行业与日线")
        if not 0<=i<len(bars) or Decimal(str(bars[i][0])) != Decimal(price):
            warnings.append("同日 K 线缺失或收盘不符")
        if len(records)>1:
            warnings.append("当日专题名单重叠，须复核")
        if date==market["day"] and group in ("排除与风险复核","一进二观察","二进三观察","龙头观察","中军观察"):
            if info.get("is_new"):
                warnings.append("来源新股标记，复核限价制度")
            if info.get("is_st") or candidate.get("st") is not False:
                warnings.append("风险标记存在或未核")
            if candidate.get("roster_status")!="正常交易":
                warnings.append(candidate.get("roster_status") or "交易资格缺失")
            if candidate.get("limit_observation",{}).get("reported")!=info.get("streak"):
                warnings.append("两源梯队不一致或未覆盖")
        line = [] if not match or not 0<=i<len(bars) or Decimal(str(bars[i][0]))!=Decimal(price) else [[days[j+offset],o,h,l,c] for j,(c,_,h,o,l)
                                    in enumerate(bars[:i+1]) if j>i-20]
        if date==market["day"] and candidate.get("limit_observation",{}).get("issue"):
            warnings.append(candidate["limit_observation"]["issue"])
        latest = date==market["day"] and match and line and (records or daily_only)
        extra = (candidate.get("extra") or {}) if latest else {}
        amount = candidate.get("amount_display_cny") if latest else None
        shares = candidate.get("shares") if latest else None
        if not latest and line and records and code in windows:
            from .collection_state import _RECORD
            raw = _RECORD.unpack_from(windows[code][0],i*_RECORD.size)
            if raw[0]==int(date.replace("-","")):
                amount,shares = round(raw[5],2),raw[6]
        current = records[0] if records else {}
        seal = current.get("seal_amount_cny")
        ratio = round(100*Decimal(str(seal))/Decimal(str(amount)),3) if seal is not None and amount and Decimal(str(amount))>0 else None
        rows.append(dict(level=current.get("streak"),opens=current.get("reported_opens",current.get("breaks")),
                         ratio=float(ratio) if ratio is not None else None,amount=amount,shares=shares,
                         cap=extra.get("total_cap_cny"),floating=extra.get("float_cap_cny"),
                         turnover=extra.get("turnover_pct",current.get("turnover_pct")),
                         code=code,name=info["name"],price=str(price),sector=sector if match else None,
                         bars=line,warnings=warnings,provider=records,roles=roles[date].get(code,[]),prior_streak=old["streak"] if old and old["name"]==info["name"] else None,
                         st=info.get("is_st"),risk=candidate.get("st") if date==market["day"] else None))
    rows = select_rows(rows,order,where)
    import json
    return json.loads(json.dumps(dict(count=len(rows),day=date,rows=rows[start:start+15],
                                      generation=market.get("generation")),default=str,allow_nan=False))


if __name__ == "__main__":
    import argparse
    from .owner import configured
    cli = argparse.ArgumentParser(description="追加本机已授权历史专题回执，不联网，不创建业务库")
    cli.add_argument("--db", type=Path, required=True)
    cli.add_argument("receipts", type=Path, nargs="+")
    args = cli.parse_args()
    try:
        db = args.db.absolute()
        _check(db == db.resolve() and configured(db), "业务库路径未核")
        count = publish(db, (decode(private_read(p)) for p in args.receipts), datetime.now(CHINA))
    except (OSError, ValueError, TypeError, KeyError, ArithmeticError, IndexError, AttributeError):
        cli.exit(1, "历史专题导入失败，请核对私有路径、权限、日期、完整分页和原版冲突。\n")
    print(f"检查 {len(args.receipts)} 页，新增 {count} 页。")
