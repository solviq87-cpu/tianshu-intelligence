"""Private descriptive replay only. Never produces execution labels."""
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from statistics import fmean
import json

from tools.verify_daily import CHINA
from . import boll_study as bs, daily_patterns as dp
from .collection_state import private_read, decode, _replace
from .facts import _check, _fingerprint
from .research_validation import _paired_path

LABELS = (*bs.NAMES, "箱体收盘突破", "均线粘合突破")
PLAN = dict(version=bs.VERSION, revision=1, warm=60, horizons=[2,5], drag_bps=[10,30],
            split="chronological-halves-purged", labels=list(LABELS))


def observe(job):
    items, source, now = job
    # Do not override missing source_time. Stop before the first unconfirmed receipt tail.
    stop = next((i for i,x in enumerate(items) if x.get("ready_time") and not x.get("source_time")),len(items))
    if stop < 35:
        return None
    trace = []
    try:
        info = bs._observed(items[:stop],source,now,trace=trace)
    except ValueError:
        return None
    bars, samples = [], []
    for i,x in enumerate(items[:stop]):
        c = x["close_cny_unadjusted"]
        bars.append(dict(close=dp._positive(c), high=dp._positive(x["high_cny"]), low=dp._positive(x["low_cny"])))
        if i >= PLAN["warm"]:
            mask = (*trace[i], dp._box(bars)["hit"], dp._averages(bars)[1])
            samples.append([x["trade_date"],float(c),mask])
    return dict(entity=info["entity_id"], cut=len(items)-stop, bars=stop, first=info["start"],
                ready=list(info["ready"].values()), hits=[sum(v is True for v in a) for a in zip(*trace)],
                samples=samples)


def collect(streams, source, now, count):
    with ProcessPoolExecutor(max_workers=6) as pool:
        rows = [r for r in pool.map(observe, ((x,source,now) for x in streams), chunksize=30) if r]
    return dict(requested=count, source=source, rows=rows)


def extract(path):
    raw = private_read(path)
    spec = decode(raw)
    now = datetime.now(CHINA)
    sources = [bs.history(spec, s, now, process=collect) for s in ("ths","tdx")]
    _check(private_read(path)==raw,"输入清单变化")
    return dict(plan=PLAN, manifest=sha256(raw).hexdigest(), at=now.isoformat(), sources=sources)


def path(block, horizon, daily, index):
    values, positions = [], 0
    for i in range(0,len(block)-horizon,horizon+1):
        returns = daily[block[i]][index]
        positions += len(returns)
        values.append(fmean(returns) if returns else None)
    if not positions:
        return dict(windows=len(values), positions=0, invested=0, paths=None)
    paths = []
    for drag in [0,*PLAN["drag_bps"]]:
        pairs = [(v-drag/100 if v is not None else 0.,0.) for v in values]
        paths.append(_paired_path(pairs)["candidate"])
    diagnostics = []
    if index < 4:
        # Four variants x two sources x two horizons x two blocks x two controls.
        for k in (4,5):
            control = [daily[block[i]][k] for i in range(0,len(block)-horizon,horizon+1)]
            pairs = [(v if v is not None else 0., fmean(c) if c else 0.) for v,c in zip(values,control)]
            diagnostics.append(bs.sign_diagnostic(pairs,64) if any(control) else None)
    return dict(controls=diagnostics, windows=len(values), positions=positions, invested=sum(v is not None for v in values),
                paths=paths, mean_active=fmean(v for v in values if v is not None))


def summarize(source, calendar):
    rows = source["rows"]
    names = range(len(LABELS))
    entities = {r["entity"] for r in rows}
    _check(len(entities)==len(rows), "重复证券")
    by_day = defaultdict(list)
    for row in rows:
        i = calendar.index(row["first"])
        seq = row["samples"]
        _check([x[0] for x in seq]==calendar[i+PLAN["warm"]:i+row["bars"]], "交易日缺口")
        for j,(d,c,mask) in enumerate(seq):
            if None not in mask:
                by_day[d].append((seq,j))
    days = calendar[PLAN["warm"]:1+max(calendar.index(d) for d in by_day)]
    _check(all(by_day[d] for d in days), "比较日无共同可判样本")
    split = len(days)//2
    sets = [set() for _ in LABELS]
    for day in days:
        for n,(seq,i) in enumerate(by_day[day]):
            for k,hit in enumerate(seq[i][2]):
                if hit:
                    sets[k].add((day,n))
    stats = []
    for k,a in enumerate(sets):
        stats.append(dict(name=LABELS[k],hits=len(a),
                          ready=sum(r["ready"][k] for r in rows) if k<4 else None,
                          all_hits=sum(r["hits"][k] for r in rows) if k<4 else None,
                          overlap=[[len(a&b),len(a|b)] for b in sets], periods=[]))
    for h in PLAN["horizons"]:
        for block in (days[:split],days[split:]):
            daily,missing = {},[0]*len(LABELS)
            for day in block[:-h]:
                daily[day] = [[] for _ in LABELS]
                for seq,i in by_day[day]:
                    for k,hit in enumerate(seq[i][2]):
                        if not hit:
                            continue
                        if i+h >= len(seq):
                            missing[k] += 1
                            continue
                        daily[day][k].append(100*(seq[i+h][1]/seq[i+1][1]-1))
            for k in names:
                all_moves = [v for a in daily.values() for v in a[k]]
                p = path(block,h,daily,k) if not missing[k] else None
                if p and p["paths"] and k < 4:
                    for j in (0,1):
                        if missing[4+j]:
                            p["controls"][j] = None
                stats[k]["periods"].append(dict(h=h,start=block[0],end=block[-1],count=len(all_moves),
                    missing=missing[k], mean=fmean(all_moves) if all_moves and not missing[k] else None,
                    path=p))
    return dict(source=source["source"], requested=source["requested"], usable=len(rows),
                cut=sum(r["cut"] for r in rows), bars=sum(r["bars"] for r in rows),
                common=sum(map(len,by_day.values())),excluded=sum(len(r["samples"]) for r in rows)-sum(map(len,by_day.values())),
                stats=stats)


def report(data, spec):
    _check(data["plan"]==PLAN, "方案不符")
    ths,tdx = data["sources"]
    from .history_market import pinned
    from .history_research import load_receipt
    calendar = [datetime.strptime(str(n),"%Y%m%d").date().isoformat()
                for n in pinned(spec["market_receipts"]["local_days"])["days"]]
    actual = defaultdict(list)
    for meta, raw in spec["receipts"]:
        for x in load_receipt(decode(private_read(meta)),private_read(raw),datetime.now(CHINA)):
            actual[x["entity_id"]].append(x["trade_date"])
    for r in ths["rows"]:
        _check(sorted(actual[r["entity"]])[:r["bars"]]==calendar[:r["bars"]],"扶摇交易日缺口")
    shared = len({r["entity"] for r in ths["rows"]}&{r["entity"] for r in tdx["rows"]})
    return dict(plan=PLAN, manifest=data["manifest"],at=data["at"],day=calendar[-1],shared=shared,
                results=[summarize(s,calendar) for s in (tdx,ths)])


def signature(path):
    raw = private_read(path)
    h = sha256(raw)
    for pair in decode(raw)["receipts"]:
        for p in pair:
            h.update(sha256(private_read(p)).digest())
    return h.hexdigest()


def publish(path, data):
    before = signature(path)
    raw = private_read(path)
    _check(data["manifest"]==sha256(raw).hexdigest(),"清单不符")
    result = report(data,decode(raw))
    _check(signature(path)==before,"原件变化")
    result["signature"] = before
    packet = dict(data=result,digest=_fingerprint(result))
    dest = path.with_suffix(".boll.json")
    _check(dest != path, "禁止覆盖配置")
    if dest.exists():
        old = json.loads(private_read(dest))
        _check(old["digest"]==_fingerprint(old["data"]) and old["data"]["day"]<=result["day"],
               "原结果异常或日期回退")
        if old["digest"]==packet["digest"]:
            return result
    _replace(dest,json.dumps(packet,allow_nan=False).encode())
    return result


def read(path,day):
    packet = json.loads(private_read(path.with_suffix(".boll.json")))
    result = packet["data"]
    _check(_fingerprint(result)==packet["digest"] and result["day"]==day
           and result["signature"]==signature(path) and result["plan"]==PLAN,"回测结果与当前批次不符")
    return result


if __name__ == "__main__":
    import argparse
    cli = argparse.ArgumentParser(description="只读本机已核日线，原子发布同目录研究摘要")
    cli.add_argument("config",type=Path)
    file = cli.parse_args().config.resolve()
    stamp = signature(file)
    data = extract(file)
    _check(stamp==signature(file),"回测期间原件变化")
    print(publish(file,data)["day"])
