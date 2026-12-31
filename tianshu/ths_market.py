"""Financial-API reference data and index observations. No credentials, I/O or writes.

Hithink-Tech-Org/Financial-API cb8ea21d0a66863ab5824921a38a34d9c58e534f,
docs/api/{meta/tickers-{list,search},a-share/{calendar-trading-days,prices},
index/a-share-index}.md. These checks cannot certify a universe, historical
membership or permission to archive data. Use the common envelope and quota.
"""

from datetime import datetime, time
from fractions import Fraction
import re

from tools.verify_daily import CHINA, _in_units, _price, _source_id
from .facts import _check, _scheduled_closure, _text
from .market import index_identity
from .ths import _date, _EPOCH, _MS, _number, _single_snapshot, _stamp


ENDPOINTS = {
    "tickers-list": "/api/meta/tickers/list",
    "tickers-search": "/api/meta/tickers/search",
    "trading-days": "/api/a-share/calendar/trading-days",
    "ths-index-list": "/api/a-share-index/catalog/ths-index-list",
    "ths-stock-list": "/api/a-share-index/constituents/ths-stock-list",
    "index-snapshot": "/api/a-share-index/prices/snapshot",
    "index-historical": "/api/a-share-index/prices/historical",
    "index-historical-batch": "/api/a-share-index/prices/historical-batch",
}
_HISTORY = ("index-historical", "index-historical-batch")
_EXCHANGES = {"SH": "SH", "SZ": "SZ", "BJ": "BJ", "SSE": "SH", "SZSE": "SZ"}


def _local(now):
    _check(isinstance(now, datetime) and now.utcoffset() is not None, "实收时点须有时区")
    return now.astimezone(CHINA)


def _since(today, years):
    try:
        return today.replace(year=today.year - years)
    except ValueError:  # Leap day.
        return today.replace(year=today.year - years, day=28)


def _code(value, *, stock=False):
    _check(isinstance(value, str) and re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ|TI)", value)
           and (not stock or not value.endswith(".TI")), "同花顺证券或指数代码无效")
    return value


def request(kind, params, *, now=None):
    """Keep requests in A shares. Limit checks precede normalization/deduplication."""
    _check(isinstance(params, dict) and isinstance(kind, str) and kind in ENDPOINTS, "名册或指数请求异常")
    query = dict(params)
    if kind.startswith("tickers-"):
        listing = kind == "tickers-list"
        allowed = {"offset"} if listing else {"q", "exchange"}
        _check(query.keys() <= {"asset_type", "limit"} | allowed, "名册参数越界")
        types = query.setdefault("asset_type", "a-share")
        _check(isinstance(types, str) and set(types.split(",")) <= {"a-share", "a-share-index"},
               "限 A 股或 A 股指数")
        limit = query.setdefault("limit", 1000 if listing else 10)
        _check(type(limit) is int and 1 <= limit <= (10000 if listing else 50), "分页数量越界")
        if listing:
            offset = query.setdefault("offset", 0)
            _check(type(offset) is int and 0 <= offset < 2**53, "名册偏移无效")
        else:
            q = query.get("q")
            _check(_text(q) and re.fullmatch(r"[\w .*()（）-]+", q)
                   and ("exchange" not in query or isinstance(query["exchange"], str)
                        and query["exchange"] in _EXCHANGES), "检索关键词或交易所无效")
    elif kind == "trading-days":
        _check(not query, "交易日历无参数")
    elif kind == "ths-index-list":
        tag = query.get("tag", "cn_concept")
        _check(query.keys() <= {"tag"} and isinstance(tag, str)
               and tag.lower() in ("cn_concept", "region", "tszs", "industry"), "指数标签无效")
        query["tag"] = tag.lower()
    else:
        one = kind in ("ths-stock-list", "index-historical")
        key = "thscode" if one else "thscodes"
        required = {key}
        if kind in _HISTORY:
            required.update(("interval", "start", "end"))
        _check(query.keys() == required and isinstance(query[key], str), "指数请求字段不符")
        codes = [_code(v.strip().upper()) for v in query[key].split(",")]
        _check(not one or len(codes) == 1, "仅支持单个指数")
        if kind in _HISTORY:
            day = _local(now if now is not None else datetime.now(CHINA)).date()
            lower = datetime.combine(_since(day, 5), time.min, CHINA)
            upper = datetime.combine(day, time.max, CHINA)
            _check(query["interval"] == "1d" and len(codes) <= 10
                   and type(query["start"]) is int and type(query["end"]) is int
                   and (lower-_EPOCH)//_MS <= query["start"] <= query["end"] <= (upper-_EPOCH)//_MS,
                   "指数历史限日线、十个代码和最近五自然年毫秒窗口")
        query[key] = ",".join(dict.fromkeys(codes))
    return query


def _ready(value, received):
    stamp = _stamp(value, received)
    _check(stamp is not None and value >= 10**12, "缺有效毫秒时点")
    return stamp


def _catalog(kind, query, row):
    meta = kind.startswith("tickers-")
    asset = row.get("asset_type") if meta else "a-share" if kind == "ths-stock-list" else "a-share-index"
    stock = asset == "a-share"
    code = _code(row.get("thscode"), stock=stock)
    ticker, suffix = code.split(".")
    _check(_text(row.get("name")) and (kind == "ths-index-list" or row.get("ticker") == ticker),
           "代码表名称或代码不符")
    item = dict(thscode=code, name=row["name"], asset_type=asset)
    if stock:
        item["entity_id"] = suffix + ":stock:" + ticker
    if meta:
        _check(asset in query["asset_type"].split(",") and row.get("currency") == "CNY"
               and (row.get("exchange") == suffix or suffix == "TI" and row.get("exchange") is None)
               and ("exchange" not in query or _EXCHANGES[query["exchange"]] == suffix),
               "名册资产、交易所或币种与请求不符")
        for field in ("list_date", "last_trade_date"):
            day = row.get(field)
            item[field] = _date(day).isoformat() if day is not None else None
        _check(None in (item["list_date"], item["last_trade_date"])
               or item["list_date"] <= item["last_trade_date"], "上市与最后交易日期倒置")
    return item


def _quote(row, snapshot):
    """An index is quoted in points. Never multiply points by shares to infer CNY."""
    opening, high, low, close = (_number(row, k, _price) for k in
                                ("open_price", "high_price", "low_price", "last_price" if snapshot else "close_price"))
    if None not in (high, low):
        _check(low <= high and all(low <= n <= high for n in (opening, close) if n is not None), "指数区间冲突")
    amount, volume = _number(row, "turnover"), row.get("volume")
    shares = None if volume is None else _in_units(volume, 1)
    _check((amount is None or amount >= 0) and (shares is None or shares < 2**53), "指数成交量额无效")
    result = dict(open_points=opening, high_points=high, low_points=low, volume_shares=shares, amount_cny=amount)
    if snapshot:
        prior = _number(row, "prev_price", _price)
        delta, pct = _number(row, "price_change"), _number(row, "price_change_ratio_pct")
        if None not in (close, prior):
            actual = Fraction(close)-Fraction(prior)
            _check((delta is None or actual == delta) and
                   (pct is None or abs(actual*100/Fraction(prior) - Fraction(pct)) <= Fraction(1, 200)),
                   "指数变动点数或涨跌幅百分点冲突")
        result.update(last_points=close, prior=prior, change_points=delta, change_pct=pct)
    else:
        result["close"] = close
    return result


def _history(query, data, received, result):
    single = "thscode" in query
    _check("adjust" in data and data["adjust"] is None
           and data.get("interval", "1d" if single else None) == "1d", "指数无复权，仅接受日线")
    wanted = [query["thscode"]] if single else query["thscodes"].split(",")
    groups = [dict(thscode=query["thscode"]) | data] if single else data["item"]
    seen = []
    for group in groups:
        code = group.get("thscode")
        bars = group.get("item")
        _check(code in wanted and code not in seen and isinstance(bars, list) and "timestamp" in group,
               "指数分组错配、缺字段或重复")
        seen.append(code)
        if not bars:
            _check(group["timestamp"] is None, "空组不能携带行情时点")
            result["empty"].append(code)
            continue
        ready = _ready(group["timestamp"], received)
        last = None
        for i, bar in enumerate(bars):
            _check(isinstance(bar, dict) and bar.get("thscode", code) == code, "指数日线跨代码")
            day = _ready(bar.get("date_ms"), received).date()
            _check(query["start"] <= bar["date_ms"] <= query["end"] and not _scheduled_closure(day)
                   and (last is None or day > last), "指数日期乱序、重复、休市或越界")
            latest = i == len(bars)-1
            _check(not latest or ready.date() == day, "最新指数日线与就绪日期冲突")
            source = ready.isoformat() if latest and ready.time() >= time(15) else None
            result["items"].append(dict(thscode=code, trade_date=day.isoformat(), source_time=source,
                                        ready_time=ready.isoformat() if latest else None, **_quote(bar, False)))
            last = day
    _check(seen == [code for code in wanted if code in seen], "指数分组顺序与查询不符")
    result["missing"] = [code for code in wanted if code not in seen]


def parse(kind, params, data, received):
    """Use exact decoded numbers. An omitted group and an empty group differ."""
    received = _local(received)
    query = request(kind, params, now=received)
    _check(isinstance(data, dict) and isinstance(data.get("item"), list)
           and all(isinstance(row, dict) for row in data["item"]), "缺同花顺业务记录")
    rows = data["item"]
    result = dict(items=[], missing=[], empty=[], received_time=received.isoformat())
    if kind in _HISTORY:
        _history(query, data, received, result)
        return result
    snapshot = kind == "index-snapshot"
    ready = None if snapshot and not rows and data.get("timestamp") is None else _ready(data.get("timestamp"), received)
    result["ready_time"] = ready.isoformat() if ready else None
    if kind == "trading-days":
        since = _since(received.date(), 1)
        previous = None
        for row in rows:
            stamp = _ready(row.get("date_ms"), received)
            day = stamp.date()
            _check(stamp.time() == time.min and row.get("date") == day.strftime("%Y%m%d")
                   and since <= day <= ready.date() and (previous is None or day > previous)
                   and not _scheduled_closure(day), "交易日必须为窗口内升序上海零点，与日期和休市安排一致")
            result["items"].append(day.isoformat())
            previous = day
        result["window_start"] = since.isoformat()
        return result
    if snapshot:
        wanted = query["thscodes"].split(",")
        _check("timestamp" in data, "指数快照缺少时刻信息")
        single = _single_snapshot(rows, data.get("total"), wanted)
        result["total"] = data["total"]
        result["missing"] = list(wanted)
        for row in rows:
            code = row.get("thscode")
            _check(code in result["missing"] and row.get("ticker") == code[:6], "指数快照错配或重复")
            result["missing"].remove(code)
            # A batch maximum cannot be attributed to an individual instrument.
            source = ready.isoformat() if single else None
            result["items"].append(dict(thscode=code, source_time=source, **_quote(row, True)))
        return result
    result["current_only"] = True
    if kind == "ths-stock-list":
        result["index"] = query["thscode"]
    if kind.startswith("tickers-"):
        _check(len(rows) <= query["limit"], "名册超出请求页长")
    seen = set()
    for row in rows:
        item = _catalog(kind, query, row)
        _check(item["thscode"] not in seen, "名册或成分重复")
        seen.add(item["thscode"])
        result["items"].append(item)
    return result


def _current(result, day):
    ready = result.get("ready_time")
    return ready and ready[:10] == day == result["received_time"][:10]


def reconcile_batch(proofs, snapshot, securities, upstream):
    """Bind named sector indexes only to unambiguous same-day, same-feed catalog entries."""
    market = snapshot["market"]
    context = (market.get("context") or {}).get("payload", {})
    aliases = {}
    if context.get("upstream") and _source_id(context["upstream"]) == _source_id(upstream):
        for kind, result in proofs:
            if result.get("current_only") and _current(result, market["trade_date"]):
                for item in result["items"]:
                    if item["asset_type"] == "a-share-index":
                        name, code = index_identity(item["name"]), index_identity(item["thscode"])
                        aliases.setdefault(name, set()).add(code)
    for kind, result in proofs:
        reconcile(kind, result, snapshot, securities=securities, aliases=aliases)


def reconcile(kind, result, snapshot, *, securities=None, aliases=None):
    """Check same-day corroboration only. No mutation of master, risk, or denominators."""
    market = snapshot["market"]
    day = market["trade_date"]
    ready = result.get("ready_time")
    if kind == "trading-days":
        if ready and result["window_start"] <= day <= ready[:10]:
            _check(day in result["items"], "当批日期不在同花顺交易日序列")
    elif result.get("current_only"):
        if _current(result, day):
            names = {e["entity_id"]: e["name"] for e in snapshot["evidence"]}
            for record in result["items"]:
                key = record.get("entity_id")
                if key in names:
                    _check(record["name"] == names[key] and (record.get("list_date") or day) <= day
                           and (record.get("last_trade_date") or day) >= day, "同日名册或成分与证券证据冲突")
                elif securities and key in securities:
                    # Suspended and no-trade names remain in the dated roster.
                    # Their last actual trade may legitimately precede today.
                    _check(record["name"] == securities[key]["name"] and (record.get("list_date") or day) <= day,
                           "同日名册或成分与未交易证券身份冲突")
    else:
        indexes = (market.get("context") or {}).get("payload", {}).get("indexes", [])
        by_code = {}
        for item in indexes:
            name = index_identity(item["name"])
            codes = (aliases or {}).get(name, {name})
            _check(len(codes) == 1, "同日板块指数名称对应多个代码，须按代码核对")
            code, = codes
            _check(name == code or not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ|TI)", name, re.I),
                   "名册不能改写已核指数代码")
            _check(code not in by_code, "指数对照重复")
            by_code[code] = item
        for row in result["items"]:
            source = row["source_time"]
            local = by_code.get(index_identity(row["thscode"]))
            if local is None or not source or source[:10] != day or datetime.fromisoformat(source).time() < time(15):
                continue
            for key, value in (("close", row.get("last_points", row.get("close"))),
                               ("prior", row.get("prior")), ("amount_cny", row["amount_cny"])):
                _check(value is None or local.get(key) is None or value == local[key], "同日指数与市场对照原件冲突")
    return result
