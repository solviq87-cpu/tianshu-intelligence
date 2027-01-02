"""Pinned, fixed-width local daily observations for the private historical view."""
from collections import Counter
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import struct

from .collection_state import private_read
from .facts import _check
from .history_market import pinned
from tools.verify_daily import CHINA

_RECORD = struct.Struct("<5If2I")
_ERRORS = (ValueError, TypeError, KeyError, OSError, IndexError, ArithmeticError, AttributeError)


def checked_window(raw, dates, row, *, partial=False):
    _check(len(raw) == len(dates)*_RECORD.size and len(dates) >= (2 if partial else 80)
           and sorted(set(dates)) == dates, "日线窗口不完整")
    bars = list(_RECORD.iter_unpack(raw))
    for expected, (day, o, h, low, c, amount, shares, _) in zip(dates, bars):
        _check(day == expected and 0 < low <= min(o, c) <= max(o, c) <= h
               and shares and math.isfinite(amount) and amount > 0, "日期、四价或股数异常")
        tolerance = max(100, amount*2e-7)
        _check(low*shares/100-tolerance <= amount <= h*shares/100+tolerance, "成交额区间异常")
    _check(row["state"] == "有成交记录" and shares == row["shares"]
           and abs(amount-float(row["wan"])*10000) <= tolerance
           and [o, h, low, c] == [Decimal(row[k])*100 for k in ("opening","high","low","close")],
           "与末日通达信原页不符")
    return dict(count=len(bars), previous=str(Decimal(bars[-2][4])/100),
                ma20=round(sum(b[4] for b in bars[-20:])/2000, 3) if len(bars) >= 20 else None,
                drawdown=round(100*(1-c/max(b[2] for b in bars[-20:])), 2) if len(bars) >= 20 else None)


def attach_status(market, entry):
    data = pinned(entry)
    at = datetime.fromisoformat(data["received_utc"])
    _check(data["day"] == market["day"] and data["method"] == "query_all_stock"
           and data["error_code"] == "0" and data["fields"] == ["code","tradeStatus","code_name"]
           and datetime.fromisoformat(data["started_utc"]) <= at <= datetime.now(CHINA)
           and at.astimezone(CHINA).date().isoformat() > market["day"], "名册来源或日期异常")
    codes = {}
    for code, state, name in data["rows"]:
        _check(re.fullmatch(r"(sh|sz)\.[0-9]{6}", code) and code not in codes
               and state in ("0","1") and isinstance(name, str), "状态码或证券异常")
        codes[code] = (state, "".join(name.split()))
    counts = Counter()
    for row in market["rows"]:
        code = row["code"]
        value = codes.get(code[-2:].lower()+"."+code[:6])
        if not value:
            status = "未覆盖"
        elif not value[1] or value[1] != "".join(row["name"].split()):
            status = "简称待核"
        elif value[0] == "0" and row.get("shares"):
            status = "停牌与成交冲突"
        else:
            status = "正常交易" if value[0] == "1" else "停牌"
        row["roster_status"] = status
        counts[status] += 1
    market["status_evidence"] = dict(counts=counts, received=at.isoformat(), sha256=entry[1])


def attach_windows(market, entry, windows, reuse=None):
    meta = pinned(entry)
    root = Path(entry[0]).parent / "bars"
    days = meta["days"]
    index = next((x for x in market["indexes"] if x["code"] == "000001.SH"), None)
    _check(index and days == [int(d.replace("-", "")) for d, _ in index["series"]]
           and days[-1] == int(market["day"].replace("-", "")) and len(days) == 103
           and datetime.fromisoformat(meta["read_at"]) <= datetime.now(CHINA), "基准日期不符")
    rejected = 0
    for row in market["rows"]:
        code = row["code"]
        if code not in meta["records"]:
            continue
        try:
            original, digest = meta["records"][code]
            old = (reuse or {}).get(code)
            raw = old[0] if old and old[3] == digest else private_read(root/(code+".day"))
            _check(sha256(raw).hexdigest() == digest and re.fullmatch("[0-9a-f]{64}", original),
                   "历史切片摘要不符")
            summary = checked_window(raw, days, row)
        except _ERRORS:
            rejected += 1
            continue
        row["window"] = summary
        windows[code] = (raw, row, original, digest)
    market["local_history"] = dict(count=len(windows), rejected=rejected, read_at=meta["read_at"],
                                   digest=entry[1], start=index["series"][0][0])


def enrich(market, spec, windows, reuse=None):
    for key, fn, args in (("dated_status", attach_status, ()), ("daily_fields", attach_fields, ()), ("local_days", attach_windows, (windows, reuse)),
                          ("short_days", attach_tails, (windows, reuse)), ("prior_pages", attach_prior, ())):
        if spec.get(key):
            try:
                fn(market, spec[key], *args)
            except _ERRORS:
                market["stats"][key+"_error"] = True


def window_items(raw, code):
    items = []
    for d, o, h, low, c, amount, shares, _ in _RECORD.iter_unpack(raw):
        items.append(dict(entity_id=code[-2:]+":stock:"+code[:6],
                          trade_date=datetime.strptime(str(d), "%Y%m%d").date().isoformat(),
                          open_cny=Decimal(o)/100, high_cny=Decimal(h)/100, low_cny=Decimal(low)/100,
                          close_cny_unadjusted=Decimal(c)/100, volume_shares=shares,
                          amount_cny=Decimal(str(round(amount, 2))), source_time=None, received_time=None))
    return items


def detail(window, market, research):
    from .history_research import analyze, chart_points, study_fields, review_fields
    from .history_workspace import components
    raw, row, original, digest = window
    code = row["code"]
    series = next(i["series"] for i in market["indexes"] if i["code"] == "000001.SH")
    series = [(day, Decimal(value) if value is not None else None) for day, value in series]
    items = window_items(raw, code)
    extra = row.get("extra")
    result = analyze(items, market["day"])
    result.update(name=row["name"], industry=dict(name=row.get("industry")), points=chart_points(items),
                  comparison="同源末日四价、股数一致，金额近似，不含盘后固定价格交易",
                  extra=extra, study=study_fields(items, series, extra), pool_checks=components(items, extra))
    from .history_features import diagnostics, followup
    from .research_validation import coverage, evidence
    result["diagnostics"] = diagnostics(result["points"], (extra or {}).get("turnover_pct"))
    for point in result["points"]:
        point["source"] = "通达信本机日线"
    for i, review in enumerate(result["review"], len(items)-len(result["review"])-1):
        review_fields(review, items[:i+1], series)
        review["followup"] = followup(result["points"], series, review["day"])
    result["validation"] = dict(windows=coverage(result["review"]),
                              unique=evidence(result["diagnostics"]["comparisons"]))
    sources = [dict(source=label, sha256=sha, received=None) for label, sha in
               (("通达信本机原文件", original), (f"{len(items)} 日切片", digest),
                ("同源末日页", market["pages"][row["page"]-1]))]
    if len(items) == 103:
        sources.append(dict(source="通达信本机读取（非发布时刻）", received=market["local_history"]["read_at"],
                            sha256=market["local_history"]["digest"]))
    else:
        sources.append(dict(source="通达信连续末段索引", received=None,
                            sha256=market["local_history"]["short_digest"]))
    if extra:
        sources.append(dict(source="通达信同日市值换手", received=None,
                            sha256=market["field_evidence"]["pages"][extra["page"]-1]))
    data = dict(mode="current_research", day=market["day"], rows=[result], sources=sources,
                batch=digest[:16], created=datetime.now(CHINA).isoformat(), local=True,
                pool_requirements=research["pool_requirements"], missing_extensions=research["missing_extensions"])
    return json.loads(json.dumps(data, default=str, allow_nan=False))


def attach_fields(market, entries):
    from .history_market import read_page
    from .collection_state import TQ_MORE
    from .market_cycle import local_limits
    pending = {r["code"]: r for r in market["rows"] if r["state"] == "有成交记录"}
    seen, pages = set(), []
    counts = Counter()
    for entry in entries:
        try:
            page = read_page(entry, True)
            values = page["Value"]
            _check(values.keys() <= pending.keys() and not seen.intersection(values), "批外或重复代码")
        except _ERRORS:
            counts["拒收页"] += 1
            continue
        pages.append(entry[1])
        seen.update(values)
        for code, item in values.items():
            try:
                _check(item.get("ErrorId", "0") == "0" and item["HqDate"] == market["day"].replace("-", ""),
                       "日期或状态不符")
                limit = local_limits(pending[code], item, market["day"], len(pages))
                if limit:
                    pending[code]["limit_observation"] = dict(limit, trading=item.get("TPFlag")=="0", day=market["day"])
                extra = {}
                for field in ("Ltsz", "Zsz", "fHSL"):
                    name, _, factor = TQ_MORE[field]
                    _check(re.fullmatch(r"[0-9]{1,12}[.][0-9]{2}", item[field]), "显示值不明")
                    extra[name] = Decimal(item[field])*factor
                _check(0 < extra["float_cap_cny"] <= extra["total_cap_cny"]
                       and extra["turnover_pct"] > 0, "市值、换手待核")
                pending[code]["extra"] = {k: str(v) for k,v in extra.items()} | {"page": len(pages)}
                amount = pending[code].get("amount_display_cny")
                if amount and Decimal(amount) > 0:
                    pending[code]["extra"]["amount_to_float_pct"] = str(
                        round(100*Decimal(amount)/extra["float_cap_cny"], 5))
                counts["市值换手"] += 1
                if item.get("Zjl_HB") == "0.00":
                    counts["资金零值待核"] += 1
            except _ERRORS:
                counts["字段待核"] += 1
    market["field_evidence"] = dict(counts=counts, pages=pages)


def attach_tails(market, entry, windows, reuse=None):
    records = pinned(entry)
    root = Path(entry[0]).parent/"tails"
    index = next((i for i in market["indexes"] if i["code"] == "000001.SH"), None)
    _check(market.get("local_history") and index, "缺基准日期")
    days = [int(d.replace("-", "")) for d,_ in index["series"]]
    count = 0
    for row in market["rows"]:
        code = row["code"]
        if code in windows or code not in records:
            continue
        try:
            original, digest, n = records[code]
            _check(type(n) is int and 2 <= n < 103 and re.fullmatch("[0-9a-f]{64}", original),
                   "非连续末段")
            old = (reuse or {}).get(code)
            raw = old[0] if old and old[3] == digest else private_read(root/(code+".day"))
            _check(sha256(raw).hexdigest() == digest, "末段摘要不符")
            summary = checked_window(raw, days[-n:], row, partial=True)
        except _ERRORS:
            continue
        row["window"] = summary
        windows[code] = (raw, row, original, digest)
        count += 1
    market["local_history"]["partial"] = count
    market["local_history"]["short_digest"] = entry[1]


def attach_prior(market, entries):
    from .history_market import read_page
    lookup = {r["code"]:r for r in market["rows"] if r.get("extra")}
    seen, pages = set(), []
    counts = Counter()
    for entry in entries:
        try:
            values = read_page(entry, True)["Value"]
            _check(not seen.intersection(values), "重复快照")
        except _ERRORS:
            counts["拒收页"] += 1
            continue
        pages.append(entry[1])
        seen.update(values)
        for code, item in values.items():
            try:
                row = lookup[code]
                _check(item.get("ErrorId","0") == "0" and re.fullmatch("[0-9]{1,8}[.][0-9]{2}", item["LastClose"])
                       and Decimal(item["LastClose"]) > 0, "快照前收无效")
                for key, ref in (("Now","close"),("Open","opening"),("Max","high"),("Min","low"),("Amount","wan")):
                    _check(Decimal(item[key]) == Decimal(row[ref]), "同源价额不符")
                _check(abs(Decimal(item["Volume"])*100-row["shares"]) <= 100, "手股差异超过一手")
                row["prior_hint"] = dict(value=item["LastClose"], page=len(pages))
                counts["快照前收"] += 1
                if row.get("window") and Decimal(row["window"]["previous"]) != Decimal(item["LastClose"]):
                    counts["不同于前次收盘"] += 1
            except _ERRORS:
                counts["待核"] += 1
    market["prior_evidence"] = dict(counts=counts, pages=pages)
