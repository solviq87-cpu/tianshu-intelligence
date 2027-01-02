"""Read-only market observations, separate from signal-bound event decisions."""
from datetime import date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
import json
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .collection_state import runtime, private_read, _replace
from .events import _document
from .facts import _check, _fingerprint
from . import ths_news

KINDS = ("flash-list", "notice-list", "notice-detail", "stock-timeline-list")
RULES = {
    "风险": "风险|撤回|更正|退市|预亏|违约|战争|袭击|冲突|伊朗|霍尔木兹|空袭|打击|爆炸",
    "政策": "政策|国务院|监管|证监会|财政部|发改委|央行|人民银行|部委",
    "宏观": "伊朗|霍尔木兹|利率|央行|美联储|汇率|经济|通胀|原油|美国|伊拉克|沙特",
    "行业": "芯片|半导体|产业|能源|汽车|票房|航运|铁路|行业|计算机|油价",
    "业绩": "报告|业绩|预告|净利|快报|分红",
}


def classify(title, entity=None):
    categories = [name for name, pattern in RULES.items() if re.search(pattern, title)]
    if entity:
        categories.append("公司")
    gulf = bool(re.search("霍尔木兹|伊朗|波斯湾", title))
    return dict(categories=categories or ["快讯"], topic="海湾局势" if gulf else None,
                major=gulf or "风险" in categories or "政策" in categories,
                caution=bool(re.search("传闻|据悉|消息称|尚未|待核|网传|或将", title)),
                correction=bool(re.search("更正|澄清|撤回|撤稿|辟谣", title)))


def map_page(kind, params, data, received, digest):
    """Validate records independently. Never increase an approved page size."""
    _check(kind in KINDS and re.fullmatch("[a-f0-9]{64}", digest), "非资讯回执")
    p = ths_news.request(kind, params)
    raw = [data] if kind == "notice-detail" else data["items"]
    _check(isinstance(raw, list) and len(raw) <= 1000, "响应条数异常")
    limit = p.get("limit", p.get("size", 100))
    out = dict(kind=kind, received=received.astimezone(CHINA).isoformat(), digest=digest,
               count=len(raw), errors={}, rows=[], excess=max(0, len(raw)-limit))
    for entry in raw[:limit]:
        try:
            if kind == "notice-detail":
                page = entry
            else:
                page = dict(items=[entry])
                if kind == "notice-list":
                    page["next_ctime"] = entry["time"]
                if kind == "stock-timeline-list":
                    page["has_more"] = False
            item, = ths_news.parse(kind, p, page, received)["items"]
            row = {k: item[k] for k in ("title", "url", "origin", "id", "seq", "guid", "topics", "source",
                                         "received_time", "published_date", "published_at", "created_at",
                                         "updated_at", "entity_id") if k in item}
            _check(all(isinstance(row.get(k), str) or row.get(k) is None for k in row if k != "topics"),
                   "字段异常")
            if row.get("url"):
                _document(row["url"])
            out["rows"].append(row)
        except (ValueError, KeyError, TypeError, AttributeError, OverflowError) as exc:
            reason = "更新时间早于创建" if str(exc) == "快讯更新早于创建" else "来源、时间或链接不完整"
            out["errors"][reason] = out["errors"].get(reason, 0)+1
    return out


def archive(db, page):
    base = runtime(Path(db))
    branch = base / (Path(db).name+".market-news")
    branch.mkdir(exist_ok=True, mode=0o700)
    _check(branch.resolve() == branch.absolute() and not branch.stat().st_mode & 0o077, "资讯目录非私有")
    name = page["received"][:10]+"-"+page["kind"]+"-"+page["digest"]+".json"
    _check(re.fullmatch(r"[0-9-]{11}[a-z-]+-[a-f0-9]{64}\.json", name), "资讯索引无效")
    import fcntl
    import os
    handle = os.open(branch, os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX)
        target = branch/name
        if target.exists():
            old = json.loads(private_read(target))
            _check(old["check"] == _fingerprint(old["page"]) and old["page"]["digest"] == page["digest"],
                   "原资讯回执冲突")
            # Repeated payloads advance connection health, never first_seen.
            marker = target.with_suffix(".last")
            last = _last(target, old["page"])
            if parse_timestamp(page["received"]) > parse_timestamp(last):
                receipt = [name, page["received"]]
                _replace(marker, json.dumps([receipt, _fingerprint(receipt)]).encode())
            return False
        _replace(target, json.dumps(dict(page=page, check=_fingerprint(page)), ensure_ascii=False).encode())
        return True
    finally:
        os.close(handle)


def _last(path, page):
    marker = path.with_suffix(".last")
    if not marker.exists():
        return page["received"]
    receipt, digest = json.loads(private_read(marker))
    _check(digest == _fingerprint(receipt) and receipt[0] == path.name
           and parse_timestamp(receipt[1]) >= parse_timestamp(page["received"]), "重复实收时刻异常")
    return receipt[1]


def public_briefs(db, now):
    result = dict(items=[], receipts=[], damaged=0)
    try:
        folder = runtime(Path(db), create=False)/(Path(db).name+".market-news")
    except FileNotFoundError:
        return result
    _check(folder.resolve() == folder.absolute(), "市场观察目录无效")
    stories, analyses, latest = {}, {}, {}
    for path in sorted(folder.glob("*.json")):
        try:
            data = json.loads(private_read(path))
            page = data["page"]
            kind, at = page["kind"], parse_timestamp(page["received"])
            _check(data["check"] == _fingerprint(page) and kind in KINDS and at <= now, "回执不完整")
            try:
                last = parse_timestamp(_last(path, page))
                if last > now:
                    last = at
            except (ValueError, OSError, TypeError, IndexError, KeyError):
                last = at
                result["damaged"] += 1
            if kind not in latest or last > parse_timestamp(latest[kind]["received"]):
                latest[kind] = {k: v for k, v in page.items() if k not in ("rows", "digest")}
                latest[kind]["received"] = last.isoformat()
                latest[kind]["first_receipt"] = page["received"]
                latest[kind]["accepted"] = len(page["rows"])
            for row in page["rows"]:
                if kind == "notice-detail":
                    analyses.setdefault(row["seq"], []).append(row)
                    continue
                _document(row["url"])
                identity = (kind, row.get("entity_id"), row.get("id") or row.get("seq"))
                stories.setdefault(identity, []).append(row)
        except (OSError, TypeError, KeyError, ValueError):
            result["damaged"] += 1
    result["receipts"] = list(latest.values())
    for versions in stories.values():
        versions.sort(key=lambda v: parse_timestamp(v["received_time"]))
        unique = []
        for row in versions:
            if unique and row.get("updated_at") and row["updated_at"] < unique[-1][1]["updated_at"]:
                continue
            state = tuple(row.get(k) for k in ("title", "updated_at", "url", "published_at"))
            if not unique or unique[-1][0] != state:
                unique.append((state, row))
        item = dict(unique[-1][1])
        item["first_seen"] = versions[0]["received_time"]
        item["earlier"] = [v for _, v in unique[:-1]]
        if item["origin"] == "notice-list":
            for detail in sorted(analyses.get(item["seq"], []), key=lambda d: parse_timestamp(d["received_time"])):
                try:
                    linked = ths_news.link_notice(item, detail)
                    item["analysis"] = linked["analysis"]
                except ValueError:
                    continue
        item.update(classify(item["title"], item.get("entity_id")))
        if item["correction"]:
            item["major"] = True
            if not item["topic"] and any(classify(v["title"])["topic"] for v in item["earlier"]):
                item["topic"] = "海湾局势"
                item["prior_topic"] = True
        result["items"].append(item)
    result["items"].sort(key=lambda v: v.get("published_at") or v.get("created_at") or v.get("published_date") or "", reverse=True)
    return result


def validate_settings(plan):
    opts, source = plan["events"], plan["routes"]["daily" if plan.get("observation_only") else "events"]
    start, end = (time.fromisoformat(opts[k]) for k in ("start_at", "end_at"))
    official = opts["official_sources"]
    _check(type(opts.get("market_observation", False)) is bool
           and opts.keys() - {"market_observation"} == {"start_at", "end_at", "interval_seconds", "official_sources", "start_date"}
           and start.tzinfo is None and end.tzinfo is None and start < end
           and type(opts["interval_seconds"]) is int and 0 < opts["interval_seconds"] <= 86400
           and date.fromisoformat(opts["start_date"]).isoformat() == opts["start_date"]
           and opts["start_date"] <= parse_timestamp(plan["valid_until"]).astimezone(CHINA).date().isoformat()
           and {source["source"], source["upstream"]} <= set(plan["sources"])
           and official in ([], [source["source"]]), "须明确公告时段、增量起日、来源及官方权限")


def next_events(plan, now, job):
    """Return the next Beijing polling instant, honouring the shared retry deadline."""
    opts = plan["events"]
    today = now.astimezone(CHINA).date()
    start, end = (datetime.combine(today, time.fromisoformat(opts[k]), CHINA) for k in ("start_at", "end_at"))
    earliest = max(start, datetime.combine(date.fromisoformat(opts["start_date"]), start.time(), CHINA))
    due = max(now, earliest, parse_timestamp(job["next"]) if "next" in job else now)
    return due if due < end else max(start + timedelta(days=1), due)


def validate_observation(plan):
    from . import ths_schedule as schedule
    opts = plan["financial_api"]
    validate_settings(plan)
    _check(plan["events"].get("market_observation") is True and not plan["events"]["official_sources"]
           and "market_dumps" not in opts and schedule.validate_routes(plan)
           and all(q.get("kind") in KINDS for q in opts.get("supplements", [])),
           "隔离情报只接受四类已核准查询，不授予官方公告或行情权限")
    _check(schedule._queries(opts,parse_timestamp(plan["valid_from"])), "缺少逐项资讯许可")


def scheduled(reader, db):
    """Keep a separate, durable slot. Never displace the official event cursor."""
    from .facts import _utc
    now = reader.checked_time()
    due = next_events(reader.plan,now,{})
    if due>now:
        return dict(state="waiting",next=_utc(due))
    opts = reader.plan["events"]
    start = datetime.combine(now.astimezone(CHINA).date(),time.fromisoformat(opts["start_at"]),CHINA)
    step = timedelta(seconds=opts["interval_seconds"])
    slot = start+((now-start)//step)*step
    future = _utc(next_events(reader.plan,slot+step,{}))
    if reader.state.get("brief_slot","")>=_utc(slot):
        return dict(state="waiting",next=future)
    reader.state["brief_slot"]=_utc(slot)
    reader.save()
    received = poll(reader,db,now)
    return dict(state="observed",next=future,received=_utc(received))


def poll(reader, db, at):
    """One expressly approved query per slot. No expansion from holdings or signals."""
    from . import ths_schedule as schedule, ths
    opts = reader.plan["events"]
    _check(opts.get("market_observation") is True and schedule.native_route(reader.plan, "daily")
           and next_events(reader.plan, at, {}) == at, "市场观察未获时段或路由授权")
    queries = [q for q in schedule._queries(reader.plan["financial_api"], at).values() if q[0] in KINDS]
    _check(queries, "未许可资讯查询")
    begin = datetime.combine(at.astimezone(CHINA).date(), time.fromisoformat(opts["start_at"]), CHINA)
    slot = int((at - begin).total_seconds()) // opts["interval_seconds"]
    kind, params = queries[slot % len(queries)]
    data, received, raw = schedule._authorized(
        reader, "daily", schedule.ENDPOINTS[kind], params,
        lambda status, body, now: ths._envelope(status, body, items=False), observation=True)
    _check(at <= received and next_events(reader.plan, received, {}) == received, "实收已过许可时段")
    page = map_page(kind, params, data, received, sha256(raw).hexdigest())
    archive(db, page)
    return received
