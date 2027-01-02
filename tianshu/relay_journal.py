"""Local post-close research journal. No route, credentials, notification or trading access."""
from decimal import Decimal
from datetime import datetime
from threading import Event, Thread
from contextlib import contextmanager
import json

from tools.verify_daily import CHINA
from .collection_state import private_read, _replace, runtime
from .facts import _check, _fingerprint


def archive_path(db):
    return runtime(db)/(db.name+".relay-observations.json")


def advance(entries, market, windows, at):
    book, groups, quotes, days, _ = windows.topics
    today = market["day"]
    _check(days[-1]==today and today < at.astimezone(CHINA).date().isoformat()
           or (days[-1]==today==at.astimezone(CHINA).date().isoformat()
               and at.astimezone(CHINA).hour>=15), "尚未收盘")
    names = {x["code"]:x["name"] for x in market["rows"]}
    changed = False
    for day in days:
        page = book.get(day,{}).get("limit-up-pool")
        if not page:
            continue
        _check(datetime.fromisoformat(page["received"])<=at, "专题实收晚于处理时间")
        if day not in entries:
            entries[day] = dict(received=page["received"], digest=page["digest"], saved=at.isoformat(),
                                rows={code:dict(name=x["name"],price=str(x["price_cny"]),level=x["streak"],
                                                reason=x.get("vendor_reason"),results={})
                                      for code,x in page["rows"].items() if x["streak"] in (1,2)})
            changed = True
        _check(entries[day]["digest"]==page["digest"], "同日原件冲突")
    if market.get("relay_review") and today in entries:
        batch = entries[today]
        if "plan" not in batch:
            batch.update(plan=market["relay_review"],plan_at=at.isoformat(),
                         lessons=market["cycle"].get("lessons",{}),version="relay-observation-1")
            changed = True
        current = market["relay_review"]
        if "eligible_rates_v1" not in batch:
            # v1 embedded a descriptive denominator, never a sorting input.
            # Allow only that aggregate to change, and bind the correction once.
            _check(_fingerprint(batch["plan"])==_fingerprint(dict(current,rates=batch["plan"].get("rates"))),
                   "同日研究原件或排序发生变化")
            batch["eligible_rates_v1"] = current.get("rates")
            changed=True
        _check(_fingerprint(dict(batch["plan"],rates=batch["eligible_rates_v1"]))==_fingerprint(current),
               "同日研究原件或排序发生变化")
    for day,batch in entries.items():
        if day not in days:
            continue
        start = days.index(day)
        for code,r in batch["rows"].items():
            offset,bars = quotes.get(code,(0,[]))
            i = start-offset
            if not (0<=i<len(bars) and names.get(code)==r["name"] and
                    Decimal(str(bars[i][0]))==Decimal(r["price"])):
                continue
            for h in (1,5,10):
                if start+h>=len(days) or i+h>=len(bars):
                    continue
                target = days[start+h]
                c,_,high,o,low = bars[i+h]
                sample = dict(day=target,close=c,high=high,opening=o,low=low,
                              move=round(100*(c/bars[i][0]-1),5))
                key = str(h)
                if key in r["results"]:
                    _check(all(r["results"][key][k]==v for k,v in sample.items()),"已归档后验冲突")
                else:
                    r["results"][key] = dict(sample,observed=at.isoformat())
                    changed=True
            if start+1>=len(days) or days[start+1]!=today or "1" not in r["results"]:
                continue
            # Only groups built from same-day eligibility, matched prior, limits and closing evidence.
            group = groups.get(today,{})
            label = f"昨{r['level']}板"
            ok, failed = (code in group.get(label+suffix,()) for suffix in ("延续","未延续"))
            if ok==failed:
                continue
            proof = dict(day=today, promoted=ok, version="eligible-limit-v1",
                         source=book[today]["limit-up-pool"]["digest"])
            if "promotion" not in r:
                r["promotion"]=proof
                changed=True
            else:
                _check(r["promotion"]==proof,"晋级证据发生冲突")
    return changed


def contrast(row, cutoff):
    # Legacy continuation booleans never established eligibility. Preserve but ignore them.
    proof = row.get("promotion", {})
    day = row["results"].get("1", {}).get("day")
    if (day and day<=cutoff and proof.get("day")==day and proof.get("source")
            and proof.get("version")=="eligible-limit-v1" and type(proof.get("promoted")) is bool):
        return proof["promoted"]
    return None


def verified(row, cutoff):
    # The local undated snapshot is only a historical contrast. Formal
    # outcomes remain in market_cycle.formal under its timed linkage gate.
    sample = contrast(row, cutoff)
    if sample is not None:
        prior = row.get("applicable_prior", {})
        if (prior.get("day")==row["results"]["1"]["day"] and prior.get("source")
                and prior.get("checked") is True and prior.get("value")==row["price"]):
            return sample
    return None


def summary(entries, today, days):
    result=[]
    for day,batch in sorted(entries.items(),reverse=True):
        if day>today:
            continue
        rows=batch["rows"]
        counts={}
        for key in ("1","5","10"):
            values=[x["results"][key]["move"] for x in rows.values()
                    if key in x["results"] and x["results"][key]["day"]<=today]
            pending = day in days and days.index(day)+int(key)>=len(days)
            counts[key]=dict(up=sum(v>0 for v in values),flat=values.count(0),down=sum(v<0 for v in values),
                             pending=len(rows) if pending else 0,missing=0 if pending else len(rows)-len(values))
        result.append(dict(day=day,total=len(rows),counts=counts,plan=batch.get("plan_at"),
                           sample_up=sum(contrast(r,today) is True for r in rows.values()),
                           sample_count=sum(contrast(r,today) is not None for r in rows.values()),
                           continued=sum(verified(r,today) is True for r in rows.values()) if day<today else 0,
                           known=sum(verified(r,today) is not None for r in rows.values()) if day<today else 0))
    return result


def detail(path, day, query, offset, cutoff):
    packet = json.loads(private_read(path))
    entries = packet["entries"]
    _check(_fingerprint(entries)==packet["digest"] and day in entries and day<=cutoff
           and 0<=offset<=100000 and len(query)<=32,"日期或筛选无效")
    batch = entries[day]
    selected = {x["code"]:x for x in batch.get("plan",{}).get("items",[])}
    results=[]
    for code,row in sorted(batch["rows"].items()):
        if query.casefold() not in (code+row["name"]).casefold():
            continue
        origin=selected.get(code,{})
        visible={k:v for k,v in row["results"].items() if v["day"]<=cutoff}
        results.append(dict(code=code,name=row["name"],price=row["price"],level=row["level"],
                            reason=row["reason"],state=origin.get("state"),rank=origin.get("verify"),
                            why=origin.get("excluded",[])+origin.get("pending",[]),
                            continued=verified(row,cutoff),sample=contrast(row,cutoff),results=visible))
    return dict(total=len(results),rows=results[offset:offset+15],received=batch["received"],saved=batch["saved"],
                plan=batch.get("plan_at"),day=day)


def sync(path,market,windows,at):
    entries={}
    if path.exists():
        packet=json.loads(private_read(path))
        entries=packet["entries"]
        _check(packet["digest"]==_fingerprint(entries),"本地研究归档校验失败")
    if advance(entries,market,windows,at):
        packet=dict(entries=entries,digest=_fingerprint(entries))
        _replace(path,json.dumps(packet,ensure_ascii=False,allow_nan=False).encode())
    return summary(entries,market["day"],windows.topics[3])


@contextmanager
def refresh(library):
    """Local manifest check only. Web service holds the existing exclusive service lock."""
    stop=Event()
    def check():
        while not stop.wait(60):
            library.read()
    if library is not None:
        thread=Thread(target=check,name="history-refresh",daemon=True)
        thread.start()
    try:
        yield
    finally:
        stop.set()
        if library is not None:
            thread.join()
