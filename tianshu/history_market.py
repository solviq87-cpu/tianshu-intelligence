"""Read pinned historical receipts as observations, without daily admission."""
from collections import Counter, defaultdict
from datetime import date, datetime
from decimal import Decimal
from hashlib import sha256
import json
import re

from .closing_rows import check_tq_page, _dated_rows
from .history_workspace import components

from .collection_state import decode, private_read
from .facts import _check
from . import ths, ths_market
from tools.verify_daily import CHINA

_ERRORS = (ValueError, OSError, KeyError, IndexError, TypeError, AttributeError, ArithmeticError)
_COLUMNS = ("Open", "High", "Low", "Close", "Volume", "Amount")
_INDEXES = {"000001.SH": "上证指数", "399001.SZ": "深证成指", "399006.SZ": "创业板指",
            "000300.SH": "沪深300", "000688.SH": "科创50", "000905.SH": "中证500"}


def pinned(entry):
    path, digest = entry
    raw = private_read(path)
    _check(sha256(raw).hexdigest() == digest, "原件摘要不符")
    return decode(raw)


def read_day(item, day, code):
    if item == {"ErrorId": "0", "Value": []}:
        return dict(state="空回执")
    _check(item["ErrorId"] == "0" and item["Date"] == [day.replace("-", "")]
           and item["Time"] == ["0"] and item.get("VolInStock", ["0"]) == ["0"]
           and set(item)-{"ErrorId", "VolInStock"} == set(_COLUMNS) | {"Date", "Time", "ForwardFactor"}
           and all(isinstance(v, list) and len(v) == 1 for k, v in item.items() if k != "ErrorId"),
           "日期或结构冲突")
    numbers = []
    for key in (*_COLUMNS, "ForwardFactor"):
        value = item[key][0]
        _check(isinstance(value, str) and re.fullmatch(r"[0-9]{1,18}(?:[.][0-9]{1,8})?", value), "数值异常")
        numbers.append(Decimal(value))
    opening, high, low, close, shares, wan, factor = numbers
    _check(0 < low <= min(opening, close) <= max(opening, close) <= high and factor > 0
           and all(n*100 == int(n*100) for n in numbers[:4]) and shares == int(shares)
           and bool(shares) == bool(wan), "量价异常")
    state = "量额为零" if not shares else "有成交记录"
    # Only flag a contradiction outside even a full last display unit.
    extra = {}
    if shares:
        entity = code[-2:]+":stock:"+code[:6]
        single = dict(ErrorId="0", has_more=False, KlinePaged=True, stock_total=1,
                      KlineTotal={code: 1}, Value={code: item})
        bar = _dated_rows(json.dumps(dict(result=single)).encode(), "tdx-tq-day", day, [entity])[entity]
        amount = bar["auction_wan"]*10000
        if not (shares < 2**53 and low*shares-100 <= amount <= high*shares+100):
            state = "量额区间冲突"
        else:
            tests = components([dict(bar, volume_shares=None, amount_cny=None)])["十四条件"]
            extra = dict(price_check=next(t["hit"] for t in tests if t["name"] == "股价"),
                         drawdown_pct=str(round((1-close/high)*100, 3)),
                         amount_display_cny=str(amount))
    return dict(state=state, opening=str(opening), high=str(high), low=str(low),
                close=str(close), shares=int(shares), wan=str(wan), forward_factor=str(factor), **extra)


def read_page(entry, info):
    data = pinned(entry)["result"]
    values = data["Value"]
    n = len(values)
    _check(isinstance(values, dict) and n and data["ErrorId"] == "0" and data["stock_total"] == n,
           "批次规模不符")
    if info:
        _check(data["StockBatchPaged"] is True and data["has_more_stock_batch"] is False
               and data["stock_batch_count"] == data["stock_batch_end_index"] == data["next_stock_batch_index"] == n
               and data["stock_batch_start_index"] == 0, "资料分页不符")
    else:
        check_tq_page(data)
    return data


def join_pages(entries, roster, day, info=False):
    records, failed, pages = {}, 0, []
    for entry in entries:
        try:
            page = read_page(entry, info)
            _check(page["Value"].keys() <= roster.keys(), "包含未知证券")
        except _ERRORS:
            failed += 1
            continue
        pages.append(entry[1])
        for code, item in page["Value"].items():
            try:
                _check(code not in records, "重复证券")
                if info:
                    _check(item["Name"] == roster[code] and isinstance(item["rs_hyname"], str)
                           and isinstance(item["rs_hycode_sim"], str), "资料不匹配")
                    records[code] = dict(industry=item["rs_hyname"], industry_id=item["rs_hycode_sim"],
                                         st={"1": True, "0": False}.get(item.get("IsSTGP")))
                else:
                    count = page["KlineTotal"][code]
                    _check(type(count) is int and (count == 1 or count == 0 and item.get("Value") == []),
                           "非单日回执")
                    records[code] = read_day(item, day, code) | {"page": len(pages)}
            except _ERRORS:
                records[code] = {} if info else dict(state="重复或异常")
    return records, failed, pages


def index_rows(spec, day):
    kind = "index-historical-batch"
    meta, content = spec
    receipt = pinned(meta)
    at = datetime.fromisoformat(receipt["received_at"])
    _check(at <= datetime.now(CHINA) and receipt["kind"] == kind and receipt["raw_sha256"] == content[1]
           and receipt["url"] == "https://fuyao.aicubes.cn"+ths_market.ENDPOINTS[kind], "指数来源异常")
    data = ths._envelope(receipt["http_status"], pinned(content), items=False)
    packet = ths_market.parse(kind, receipt["query"], data, at)
    groups = defaultdict(list)
    for item in packet["items"]:
        if item["thscode"] in _INDEXES and item["trade_date"] <= day:
            groups[item["thscode"]].append(item)
    result = []
    for code, rows in groups.items():
        last = rows[-1]
        prior = rows[-2]["close"] if len(rows)>1 else None
        if last["trade_date"] == day and last["close"] is not None:
            result.append(dict(name=_INDEXES[code], code=code, received=packet["received_time"],
                               series=[[v["trade_date"], v["close"]] for v in rows],
                               digest=content[1],
                               prior_day=rows[-2]["trade_date"] if prior else None,
                               change=str(last["close"]-prior) if prior else None,
                               pct=str(round((last["close"]/prior-1)*100, 2)) if prior else None,
                               **last))
    return result


def market_config(spec, research):
    if spec.get("market_receipts"):
        return spec["market_receipts"]
    if spec.get("market_pages") and research and research.get("day"):
        config = spec["market_pages"]
        return dict(roster=[spec["names"], config["roster"]], days=config["pages"],
                    profiles=spec.get("industry_pages", []), day=research["day"])


def snapshot(spec):
    day = date.fromisoformat(spec["day"]).isoformat()
    _check(day < datetime.now(CHINA).date().isoformat(), "仅接入历史回执")
    master = pinned(spec["roster"])["result"]
    roster = {r["Code"]: r["Name"] for r in master["Value"]}
    _check(master["ErrorId"] == "0" and len(roster) == len(master["Value"]) > 0
           and all(re.fullmatch(r"[0-9]{6}[.](?:SH|SZ|BJ)", k) and isinstance(v, str) and v
                   for k, v in roster.items()), "候选名册异常")
    quotes, failed, pages = join_pages(spec["days"], roster, day)
    info, failed_info, metadata = join_pages(spec["profiles"], roster, day, True)
    rows = [dict(code=k, name=v, **info.get(k, {}), **quotes.get(k, dict(state="缺回执")))
            for k, v in roster.items()]
    valid = [r for r in rows if r["state"] == "有成交记录"]
    counts = Counter(r["state"] for r in rows)
    stats = dict(price_matches=sum(r["price_check"] for r in valid), counts=counts, accepted=len(valid), failed=failed, failed_info=failed_info,
                 profiles=sum(bool(r.get("industry")) for r in rows), pages=len(pages),
                 up=sum(Decimal(r["close"]) > Decimal(r["opening"]) for r in valid),
                 flat=sum(Decimal(r["close"]) == Decimal(r["opening"]) for r in valid),
                 shares=sum(r["shares"] for r in valid) if valid else None,
                 wan=str(sum(Decimal(r["wan"]) for r in valid)) if valid else None)
    indexes = []
    if spec.get("indexes"):
        try:
            indexes = index_rows(spec["indexes"], day)
        except _ERRORS:
            stats["index_error"] = True
    sectors = []
    if spec.get("sector_windows"):
        try:
            sectors = sector_windows(spec["sector_windows"], indexes, rows)
        except _ERRORS:
            stats["sector_error"] = True
    return dict(day=day, rows=rows, stats=stats, indexes=indexes, sectors=sectors, mode="historical_receipts",
                roster=spec["roster"][1], pages=pages, profiles=metadata,
                created=datetime.now(CHINA).isoformat())


def sector_windows(entry, indexes, rows):
    """Use relative closes only. No guessed scale, share units or point-in-time membership."""
    from pathlib import Path
    from struct import iter_unpack

    meta = pinned(entry)
    root = Path(entry[0]).parent
    cfg = private_read(root/"tdxzs3.cfg")
    _check(sha256(cfg).hexdigest() == meta["cfg"], "板块定义摘要不符")
    definitions = defaultdict(set)
    for line in cfg.decode("gbk").splitlines():
        fields = line.split("|")
        if len(fields) >= 6:
            definitions[fields[1]].add((fields[0], fields[-1]))
    dates = next((i["series"] for i in indexes if i["code"] == "000001.SH"), [])
    days = [d for d, _ in dates]
    _check(len(days) == 103 and days == sorted(set(days)), "板块基准日期不完整")
    profiles = {(r.get("industry"), r.get("industry_id")) for r in rows}
    result = {}
    for code, record in meta["series"].items():
        try:
            name_id, name, original, digest = record
            _check(re.fullmatch("881[0-9]{3}", code) and re.fullmatch("[0-9a-f]{64}", original)
                   and definitions[code] == {(name, name_id)} and (name, name_id) in profiles,
                   "板块定义冲突")
            raw = private_read(root/(code+".day"))
            _check(len(raw) == len(days)*32 and sha256(raw).hexdigest() == digest, "板块切片不符")
            closes = []
            for day, (d, o, h, low, c) in zip(days, iter_unpack("<5I12x", raw), strict=True):
                _check(str(d) == day.replace("-", "") and 0 < low <= min(o,c) <= max(o,c) <= h,
                       "板块日期或四价冲突")
                closes.append(c)
            returns = {str(n): round(100*(closes[-1]/closes[-1-n]-1), 4) for n in (1,5,20,60)}
            trace = [[d, round(100*c/closes[0], 5)] for d,c in zip(days,closes)]
            _check(name_id not in result, "重复行业")
            result[name_id] = dict(name=name, code=code, returns=returns, series=trace,
                                   original=original, digest=digest)
        except _ERRORS:
            continue
    return list(result.values())
