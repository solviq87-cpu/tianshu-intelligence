"""Owner's research filter over the immutable historical relay lists, never a pool."""
from collections import Counter
from decimal import Decimal
from fractions import Fraction
import re

from .daily_patterns import _volume_breakout
from .facts import _check


FIRST, SECOND = "一进二观察", "二进三观察"


def technical(bars):
    close, qty, high, opening, low = bars[-1]
    result = dict(yang=close>opening, prev_up=close>bars[-2][0] if len(bars)>1 else None)
    if len(bars)>=4:
        result.update(three=all(c>o for c,_,_,o,_ in bars[-3:]),
                      step=bars[-3][0]<bars[-2][0]<close,
                      raw3=round(100*(close/bars[-4][0]-1),3))
    if len(bars)<21:
        return result
    peak = max(b[2] for b in bars[-21:-1])
    floor = min(b[4] for b in bars[-21:-1])
    prior = sum(b[1] for b in bars[-6:-1])
    result.update(peak=peak, floor=floor, pre20=round(100*(bars[-2][0]/bars[-21][0]-1),2),
                  touch=high>=peak>close)
    if not prior or not all(b[1] for b in bars[-6:]):
        return result
    prepared = [dict(close=Fraction(str(c)), high=Fraction(str(h)),volume=Fraction(v))
                for c,v,h,_,_ in bars[-21:]]
    _,hit,_ = _volume_breakout(prepared,prepared[-1]["close"])
    result.update(ratio=round(5*qty/prior,3), expanded=5*qty>prior, breakout=hit,
                  breakdown=close<floor and 5*qty>prior)
    return result


def classify(code,row,x,tech,themes):
    extra = row.get("extra") or {}
    cap = Decimal(extra["total_cap_cny"])/100000000 if extra.get("total_cap_cny") else None
    obs = row.get("limit_observation") or {}
    out,wait = [],[]
    if (row.get("st") is not False or x["is_st"] or x["is_new"] or row.get("roster_status")!="正常交易"
            or obs.get("issue") or obs.get("reported")!=x["streak"] or row.get("name")!=x["name"]
            or Decimal(row["close"])!=Decimal(x["price_cny"])):
        out.append("风险标记、资格或两源核验未通过")
    if not re.fullmatch(r"(?:(?:600|601|603|605)\d{3}\.SH|00\d{4}\.SZ)",code):
        out.append("不在沪深主板偏好范围")
    if cap is None:
        wait.append("总市值待核")
    elif not 30<=cap<=150:
        out.append("总市值不在 30–150 亿")
    elif cap<50:
        wait.append("小市值活跃备选" if tech.get("expanded") else "小市值未证实放量")
    if "一字板" in obs.get("tags",[]):
        out.append("原日一字封板，可成交性不足")
    if tech.get("breakdown"):
        out.append("放量跌破前低")
    if not tech.get("peak"):
        wait.append("连续压力窗口不足")
    elif Decimal(str(tech["peak"]))>Decimal(row["close"]):
        wait.append("未越过前 20 日高点")
    if not themes:
        wait.append("同题材前排或中军依据不足")
    if not x.get("seal_amount_cny") or not x.get("max_seal_amount_cny"):
        wait.append("缺有效封单额")
    if not extra.get("turnover_pct"):
        wait.append("换手待核")
    return dict(cap=float(cap) if cap is not None else None,turnover=extra.get("turnover_pct"),
                excluded=out, pending=wait, state="风险或偏好排除" if out else "等待确认")


def screen(market,frame,groups,names,up,quotes,roles,tracks,received):
    items = []
    for label in (FIRST,SECOND):
        for code in groups.get(label,[]):
            row,x = names[code],up[code]
            bars = quotes.get(code,(0,[]))[1]
            if bars and Decimal(str(bars[-1][0]))!=Decimal(row["close"]):
                bars = []
            t = technical(bars) if bars else {}
            tags = [dict(name=r["name"],role=r["role"],days=tracks[r["name"]]["days"],count=r["count"])
                    for r in roles.get(code,[]) if r["role"] in ("龙头","中军")]
            detail = classify(code,row,x,t,tags)
            item = dict(code=code,name=row["name"],lane=label[:3],price=str(row["close"]),
                        amount=row.get("amount_display_cny"),shares=row.get("shares"),tech=t,tags=tags,
                        topic=x.get("vendor_reason"),minute=x.get("limit_up_minute"),opens=x.get("reported_opens"),
                        seal=str(x["seal_amount_cny"]),peak_seal=str(x["max_seal_amount_cny"]),
                        labels=row.get("observed",[]),**detail)
            items.append(item)
    _check(len({i["code"] for i in items})==len(items),"母榜重复")
    def order(i):
        return (bool(i["excluded"]),bool(i["pending"]),-max((x["days"] for x in i["tags"]),default=0),
                -Decimal(i["seal"])/max(Decimal(1),Decimal(i["peak_seal"])),i["code"])
    items.sort(key=order)
    ready = [i for i in items if not i["excluded"] and not i["pending"]]
    for rank,i in enumerate(ready,1):
        if rank<=3:
            i["verify"] = rank
            i["state"] = "优先关注"
        else:
            i["pending"].append("排在前三核验位之后")
    return dict(day=frame["day"],received=received,level=frame.get("level"),phase=frame.get("phase"),
                volume=frame.get("volume"),height=frame["topics"]["high"],rates=frame["topics"].get("rates"),
                counts=dict(Counter(i["state"] for i in items)),items=items)


def lessons(bars, records, end):
    # Last ten mature dates plus the pending close. No later candle in the trigger.
    for j in range(max(20,len(bars)-11),len(bars)):
        c,v,h,o,_ = bars[j]
        last = bars[j-20:j]
        peak = max(x[2] for x in last)
        low = min(x[4] for x in last)
        avg = sum(x[1] for x in last[-5:])
        if not avg:
            continue
        pos = end-len(bars)+j
        signals = {"阳线但低于相邻收盘": c>o and c<last[-1][0],
                   "三阳且收盘逐步抬高": c>o and all(x[0]>x[3] for x in last[-2:]) and last[-2][0]<last[-1][0]<c,
                   "放量触前高未站稳": h>=peak>c and 50*v>13*avg,
                   "放量跌破二十日低": c<low and 5*v>avg,
                   "原放量突破二十日高": c>=peak and 50*v>13*avg and technical(bars[j-20:j+1])["breakout"]}
        for label,hit in signals.items():
            row = records.setdefault(label,Counter())
            row["known"]+=1
            if not hit:
                continue
            if pos==end-1:
                row["pending"]+=1
            else:
                move = bars[j+1][0]-c
                row["up" if move>0 else "down" if move<0 else "flat"]+=1
