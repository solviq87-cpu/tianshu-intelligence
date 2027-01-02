"""Offline evidence contracts for Financial-API special data and auction context.

Hithink-Tech-Org/Financial-API cb8ea21d0a66863ab5824921a38a34d9c58e534f
docs/api/a-share/{limit-up-data,special-data-limit-up-statistics,
special-data-abnormal-monitor-list,anomaly-analysis,auction,auction-opportunities}.md
Auction snapshot remains in ths. A list, summary or vendor warning does not
certify a closing seal, a trade timestamp, a local trigger or risk clearance.
"""

from datetime import date, datetime, time
import re

from tools.verify_daily import CHINA, _price, _quote_number
from .facts import _check, _text
from .ths import _EPOCH, _MS, _date, _stamp


_SORT = {
    "limit-up-pool": ("last_price", "continue_day_cnt", "seal_money", "limit_up_time"),
    "limit-down-pool": ("last_limit_time", "first_limit_time", "last_price", "price_change_ratio_pct",
                        "turnover_ratio_pct"),
    "limit-break-pool": ("price_change_ratio_pct", "open_times", "last_price", "turnover_ratio_pct", "turnover"),
}
_LADDER = "limit-up-ladder"
_STATS = "limit-up-statistics"
_WATCH = "abnormal-monitor-list"
_BY_CODE = "anomaly-analysis-stock"
_BY_TAG = "anomaly-analysis-list"
_OPP = "auction-stock-opportunities"
_BENCH = "short-term-benchmark"
ENDPOINTS = {k: "/api/a-share/special-data/" + k for k in (*_SORT, _LADDER, _STATS, _WATCH, _BY_CODE, _BY_TAG, _OPP)}
ENDPOINTS[_BENCH] = "/api/a-share/auction/" + _BENCH
_TAGS = {"LIMIT_UP", "LIMIT_DOWN", "SHARP_RISE", "SHARP_FALL", "RAPID_RALLY", "RAPID_DECLINE"}
_LEVELS = {"two_board": 2, "three_board": 3, "four_board": 4, "five_board": 5, "six_board": 6, "seven_over": 7}
_PAGE = {**dict.fromkeys(_SORT, (50, 200)), _WATCH: (30, 30), _OPP: (20, 20)}


def _count(value, low=0, high=2**53-1):
    _check(type(value) is int and low <= value <= high, "数量、页码或档位越界")
    return value


def _midnight(value):
    # A calendar label, not an observation. Monitor end dates can be in the future.
    _count(value, high=(datetime(9999, 12, 31, tzinfo=CHINA) - _EPOCH) // _MS)
    instant = _EPOCH + value * _MS
    _check(instant.time() == time.min, "日期须为上海零点毫秒")
    return instant.date().isoformat()


def _code(value):
    _check(isinstance(value, str) and re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ)", value), "同花顺证券标识无效")
    return value[-2:] + ":stock:" + value[:6]


def request(kind, params):
    """Require explicit query days where fallback dates would be ambiguous."""
    _check(isinstance(params, dict) and isinstance(kind, str) and kind in ENDPOINTS, "未知同花顺专题请求")
    q = {}
    if kind in _PAGE:
        default, maximum = _PAGE[kind]
        q.update(page=_count(params.get("page", 1), 1), size=_count(params.get("size", default), 1, maximum))
    if kind in _SORT:
        _midnight(params.get("date_ms"))
        q.update(date_ms=params["date_ms"], sort_field=params.get("sort_field", _SORT[kind][0]),
                 sort_dir=params.get("sort_dir", "desc"))
        _check(q["sort_field"] in _SORT[kind] and q["sort_dir"] in ("asc", "desc"), "池排序参数无效")
    if kind in (_BENCH, _STATS, _OPP):
        q["date"] = _date(params.get("date")).isoformat()
    if kind == _WATCH:
        q["state"] = params.get("state", "current")
        _check(q["state"] in ("current", "history"), "监控范围无效")
    if kind == _OPP:
        exclude = params.get("exclude_st", False)
        _check(type(exclude) is bool or exclude in ("true", "false"), "ST 参数无效")
        q.update(exclude_st=str(exclude).lower(), market=params.get("market", "a_share"),
                 sort_by=params.get("sort_by", "warn_time"), sort_order=params.get("sort_order", "desc"))
        _check(q["market"] in ("a_share", "sh_sz_main", "sh_a", "sz_a", "gem", "star")
               and q["sort_by"] in ("warn_time", "warn_type") and q["sort_order"] in ("asc", "desc"),
               "竞价机会范围或排序无效")
    for key, kinds in (("tag_codes", (_BY_TAG,)), ("thscodes", (_BY_CODE, _OPP)), ("warn_types", (_OPP,))):
        if kind not in kinds or key not in params and kind != _BY_CODE:
            continue
        value = params.get(key)
        _check(isinstance(value, str) and value, "缺请求代码")
        tokens = value.upper().split(",")
        if key == "thscodes":
            _check(len(tokens) <= 50 and all(_code(t) for t in tokens), "单次代码数超过五十")
        elif key == "warn_types":
            _check(all(re.fullmatch(r"687(?:1[0-9]|2[0-7])", t) for t in tokens), "竞价机会类型无效")
        else:
            _check(set(tokens) <= _TAGS, "异动标签无效")
        q[key] = ",".join(dict.fromkeys(tokens))
    _check(params.keys() <= q.keys(), "请求含未支持的字段")
    return q


def _records(value):
    _check(isinstance(value, list) and all(isinstance(x, dict) for x in value), "明细格式错误")
    return value


def _page(kind, q, raw, count):
    p = raw["pagination"]
    _check(isinstance(p, dict) and _count(p["page"], 1) == q["page"] and
           _count(p["size"], 1) == q["size"] and count <= q["size"], "分页回显或条数不符")
    size, page, total = p["size"], p["page"], p["total"]
    if kind in _SORT or total is not None:
        pages = (_count(total) + size - 1) // size
        _check(page <= max(pages, 1) and count == min(size, total-(page-1)*size), "分页覆盖与总数不符")
        if kind in _SORT:
            _check(_count(p["pages"]) == pages or not total and p["pages"] == 1, "总页数不符")
        else:
            _check(p["has_next"] is (page < pages), "翻页标记不符")
        more = page < pages
    else:
        more = p["has_next"]
        _check(type(more) is bool, "翻页标记无效")
    return dict(page=page, size=size, total=total, has_next=more, single_page=page == 1 and not more)


def _identity(row, *, anomaly=False):
    key = _code(row["thscode"])
    name = row["stock_name"] if anomaly else row["name"]
    _check(_text(name) and (anomaly or row["ticker"] == key[-6:]), "名称或纯代码不符")
    return dict(entity_id=key, name=name, source_time=None)


def _nonnegative(value):
    _check(_quote_number(value) >= 0, "金额、换手或数量为负")
    return value


def _minute(text, day, ready):
    _check(isinstance(text, str) and re.fullmatch(r"[0-9]{2}:[0-9]{2}", text)
           and ("09:25" <= text <= "11:30" or "13:00" <= text <= "15:00")
           and datetime.combine(_date(day), time.fromisoformat(text), CHINA) <= ready,
           "涨跌停分钟无效或晚于数据就绪")
    return text


def _pool(kind, row, day, ready):
    item = _identity(row)
    item.update(price_cny=_price(row["last_price"]), change_pct=_quote_number(row["price_change_ratio_pct"]))
    if kind == "limit-up-pool":
        item.update(limit_up_minute=_minute(row["limit_up_time"], day, ready),
                    seal_amount_cny=_nonnegative(row["seal_money"]),
                    max_seal_amount_cny=_nonnegative(row["max_seal_money"]),
                    streak=_count(row["continue_day_cnt"], 1), is_st=row["is_st"], is_new=row["is_new"])
        _check(item["max_seal_amount_cny"] >= item["seal_amount_cny"]
               and all(type(item[k]) is bool for k in ("is_st", "is_new")), "封单峰值或风险标记无效")
        reason = row.get("limit_up_reason")
        if isinstance(reason, str) and 0 < len(reason.strip()) <= 256:
            item["vendor_reason"] = reason.strip()
        if row.get("open_times") is not None:
            item["reported_opens"] = _count(row["open_times"])
    else:
        item["turnover_pct"] = _nonnegative(row["turnover_ratio_pct"])
        if kind == "limit-down-pool":
            item.update(first_limit_minute=_minute(row["first_limit_time"], day, ready),
                        last_limit_minute=_minute(row["last_limit_time"], day, ready))
            _check(item["first_limit_minute"] <= item["last_limit_minute"], "跌停起止分钟倒置")
        else:
            item["turnover_raw"] = _nonnegative(row["turnover"])
            if row["open_times"] is not None:
                item["breaks"] = _count(row["open_times"], 1)
            for field in ("first_seal_time", "last_seal_time"):
                if row.get(field):
                    item[field] = _minute(row[field], day, ready)
            if "first_seal_time" in item and "last_seal_time" in item:
                _check(item["first_seal_time"] <= item["last_seal_time"], "封板区间倒置")
    return item


def _ladder(data, ready):
    window = data["window"]
    days, caps = window["date_list"], window["board_caps"]
    _check(isinstance(days, list) and len(days) == _count(window["length"], 1, 30)
           and caps.keys() == _LEVELS.keys(), "连板窗口或板位上限不符")
    dates = {}
    for value in days:
        _check(isinstance(value, str) and re.fullmatch(r"[0-9]{8}|[0-9]{4}-[0-9]{2}-[0-9]{2}", value) and value not in dates, "梯队日期无效")
        d = date.fromisoformat(value)
        _check(d <= ready.date() and d.isoformat() not in dates.values(), "梯队日期重复或晚于就绪日")
        dates[value] = d.isoformat()
    records = _records(data["item"])
    _check([v["date"] for v in records] == days, "梯队日期与窗口不一致")
    items = []
    for group in records:
        day, boards = dates[group["date"]], group["boards"]
        _check(boards.keys() == _LEVELS.keys(), "梯队缺档")
        seen = set()
        for key, level in _LEVELS.items():
            batch = _records(boards[key])
            _check((key == "seven_over" and caps[key] is None) or len(batch) <= _count(caps[key]), "梯队超过原始档位容量")
            for row in batch:
                item = _identity(row)
                n = _count(row["board_num"], 2)
                _check(min(n, 7) == level and item["entity_id"] not in seen, "同日梯队重复或连板档位冲突")
                seen.add(item["entity_id"])
                # Never import seal_nextday, including for older rows.
                items.append(dict(item, trade_date=day, streak=n))
    return dict(items=items, board_caps=caps, capped=True, dates=list(dates.values()))


def _ratio(value):
    if value is not None:
        _check(0 <= _quote_number(value) <= 1, "比例应为零到一的小数")
    return value


def _statistics(data):
    count, opened, touched = (_count(data[k]) for k in
                              ("limit_up_stock_count", "open_stock_count", "touched_limit_up_stock_count"))
    seal_rate = _ratio(data["seal_rate"])
    _check(count + opened == touched and (touched or seal_rate is None), "封板汇总分母冲突")
    groups, exact = {}, {}
    for row in _records(data["page_boards"]):
        key = row["board_level"]
        rate = _ratio(row["promotion_rate"])
        _check(key in ("one", "two", "three", "four", "five_plus") and key not in groups
               and (key != "one" or rate is None), "晋级统计档位冲突")
        groups[key] = dict(count=_count(row["stock_count"]), promotion_ratio=rate)
    for row in _records(data["exact_boards"]):
        key = str(_count(row["board_num"], 2))
        _check(key not in exact, "精确板数重复")
        exact[key] = _count(row["stock_count"])
    _check(sum(exact.values()) <= count and sum(item["count"] for item in groups.values()) <= count,
           "档位家数超过封板总数")
    return dict(limit_up_count=count, opened_count=opened, touched_count=touched, seal_ratio=seal_rate,
                page_boards=groups, exact_boards=exact)


def _watch(row):
    code, name = row["thscode"], row["name"]
    start = _midnight(row["start_date_ms"])
    end = None if row["end_date_ms"] is None else _midnight(row["end_date_ms"])
    typ = row["monitor_type"]
    _check((end is None or start <= end) and type(typ) is int and (name is None or isinstance(name, str))
           and row["monitor_label"] == ("严重异动" if typ in (1, 2) else "重点监控"), "监控区间或类型冲突")
    return dict(entity_id=None if code in (None, "") else _code(code), thscode=code, name=name,
                start_date=start, end_date=end, monitor_type=typ, risk_label=row["monitor_label"], source_time=None)


def _opportunity(row, q, day, ready):
    at = _stamp(row["warn_timestamp"], ready)
    _check(at and at.date().isoformat() == day and _text(row["warn_type"])
           and ("warn_types" not in q or row["warn_type"] in q["warn_types"].split(",")), "竞价异动日期或类型冲突")
    item = dict(_identity(row), warn_type=row["warn_type"], event_time=at.isoformat())
    for field, raw in (("bid_price_cny", "bid_price"), ("bid_change_ratio", "bid_change_ratio"),
                       ("bid_amount_cny", "bid_amount"), ("previous_amount_cny", "previous_amount"),
                       ("bid_volume_raw", "bid_volume"), ("previous_volume_raw", "previous_volume")):
        value = row[raw]
        item[field] = None if value is None else (_quote_number if raw == "bid_change_ratio" else _nonnegative)(value)
    return item


def _parse(kind, q, data, received):
    received = received.astimezone(CHINA)
    ready = received if kind == _WATCH else _stamp(data["timestamp"], received)
    _check(ready is not None, "缺数据时间")
    result = dict(kind=kind, received_time=received.isoformat(), items=[])
    if kind != _WATCH:
        clock = ("assembled_at" if kind == _BENCH else "sampled_at" if kind in (_STATS, _OPP) else "ready_at")
        result[clock] = ready.isoformat()
    day = q.get("date")
    if kind in _SORT:
        day = _midnight(q["date_ms"])
    elif kind == _BENCH:
        _check(day == data["date"] == _midnight(data["date_ms"]), "竞价基准交易日冲突")
    elif kind in (_STATS, _OPP):
        _check(day == data["trade_date"], "请求交易日与返回值不同")
        if kind == _OPP:
            mode = data["mode"]
            _check(mode in ("history", "real_time") and (mode == "history" or day == received.date().isoformat()),
                   "竞价异动模式或日期不符")
            result["mode"] = mode
        else:
            now = received.date()
            _check(_date(day).timetuple()[:3] >= (now.year-1, now.month, now.day), "统计超过一年窗口")
    elif kind in (_BY_CODE, _BY_TAG):
        _check(ready.date() == received.date(), "当日异动不可用历史快照替代")
        day = ready.date().isoformat()
    _check(not day or day <= ready.date().isoformat(), "交易日期晚于数据时点")
    result["trade_date"] = day
    if kind == _LADDER:
        return dict(result, **_ladder(data, ready))
    if kind == _STATS:
        return dict(result, **_statistics(data))
    rows = _records(data["item"])
    if kind in _PAGE:
        result["pagination"] = _page(kind, q, data, len(rows))
    if kind == _WATCH:
        result["state"] = q["state"]
    wanted = q.get("thscodes", "").split(",") if "thscodes" in q else None
    seen = set()
    for row in rows:
        if kind in _SORT:
            item = _pool(kind, row, day, ready)
        elif kind == _BENCH:
            item = dict(_identity(row), auction_pct=_quote_number(row["auction_pct"]))
        elif kind == _WATCH:
            item = _watch(row)
        elif kind == _OPP:
            item = _opportunity(row, q, day, ready)
        else:
            _check(_text(row["tag_name"]), "异动标签缺失")
            item = dict(_identity(row, anomaly=True), tag_name=row["tag_name"])
        _check(wanted is None or row["thscode"] in wanted, "包含未请求的股票")
        if kind in _SORT or kind in (_BENCH, _OPP):
            ident = (item["entity_id"], item.get("warn_type"), item.get("event_time"))
            _check(ident not in seen, "专题内重复股票或竞价异动")
            seen.add(ident)
        result["items"].append(dict(item, trade_date=day))
    return result


def parse(kind, params, data, received):
    """Consume decoded payload.data. No inferred coverage or trading eligibility."""
    _check(isinstance(received, datetime) and received.utcoffset() is not None and isinstance(data, dict),
           "专题回包缺少时区或数据对象")
    try:
        return _parse(kind, request(kind, params), data, received)
    except (AttributeError, TypeError, KeyError, ArithmeticError) as exc:
        raise ValueError("同花顺专题回包存在缺项或无效类型") from exc


def reconcile(kind, result, snapshot):
    """Cross-check overlapping daily facts. Never change the signed daily input."""
    market = snapshot["market"]
    day = _date(market["trade_date"]).isoformat()
    _check(result["kind"] == kind and result["trade_date"] in (None, day), "专题与日线交易日不符")
    evidence = {ev["entity_id"]: ev for ev in snapshot["evidence"]}
    _check(len(evidence) == len(snapshot["evidence"]), "日线补充证券重复")
    if kind not in _SORT and kind != _LADDER:
        return result
    after_close = datetime.fromisoformat(result["ready_at"]) >= datetime.combine(_date(day), time(15), CHINA)
    for item in result["items"]:
        ev = evidence.get(item["entity_id"])
        if not ev or item["trade_date"] != day:
            continue
        _check(ev["trade_date"] == day and ev["name"] == item["name"]
               and ("is_st" not in item or ev.get("is_st") in (None, item["is_st"])), "专题证券身份或ST标志冲突")
        bar = ev.get("bar", {}).get("payload", {})
        if "price_cny" in item:
            _check((bar.get("low") is None or bar["low"] <= item["price_cny"])
                   and (bar.get("high") is None or item["price_cny"] <= bar["high"]), "专题价格超出当日日线范围")
        if not after_close:
            continue
        # Closing membership can disprove an existing claim. A minute label
        # cannot certify a seal time, nor can a ready clock certify a match.
        fields = ev.get("pattern_inputs", {}).get("payload", {}).get("values", {})
        for key in ("streak", "seal_amount_cny", "breaks"):
            if key in item and fields.get(key) is not None:
                _check(fields[key] == item[key], "专题与策略原始分项冲突")
        if "streak" in item:
            boards = market.get("relay", {}).get("payload", {}).get("boards") or {}
            for board in boards.get("items", []):
                if board["entity_id"] == item["entity_id"]:
                    _check(board["streak"] == item["streak"], "专题与接力连板数冲突")
    return result
