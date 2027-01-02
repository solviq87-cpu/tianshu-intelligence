"""Project private, authorized spot receipts onto the existing v0 trade contract.

No requests, credentials or implied permission. The reader owns the
raw bytes, arrival clock, upstream binding and quota. The session owns the
dated master, trading status, limits, conflict checks and 15-second decision.
"""
from datetime import datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256
import json
import re
from typing import NamedTuple

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _in_units, _local_stamp, _price, _reported_number
from .collection_state import TQ_MORE, TQMethodUnavailable
from .facts import _check, _scheduled_closure, _text, _utc
from .session import market_phase, phase_end


_STOCK = re.compile(r"(?:SH:stock:(?:60[0-9]|688)|SZ:stock:(?:00|30)[0-9])[0-9]{3}")
_WIRE = {
    "tencent-quote": re.compile(r'v_(sh|sz)([0-9]{6})="([^";\r\n]+)"'),
    "sina-quote": re.compile(r'var hq_str_(sh|sz)([0-9]{6})="([^";\r\n]+)"'),
}


def _unique(pairs):
    # A repeated field invalidates its containing object, not adjacent rows.
    obj = dict(pairs)
    return obj if len(obj) == len(pairs) else None


def _clist(raw):
    body = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique, parse_float=Decimal,
                      parse_constant=Decimal)
    data = body.get("data") if isinstance(body, dict) else None
    _check(isinstance(data, dict) and data.keys() == {"total", "diff"}
           and body.keys() <= {"rc", "rt", "svr", "lt", "full", "dlmkts", "data"}
           and type(body.get("rc")) is int and body["rc"] == 0
           and type(data.get("total")) is int and isinstance(data.get("diff"), list)
           and data["total"] >= len(data["diff"]), "批量报价原件结构或总数无效")
    return data["diff"]


def _no_halt(name):
    # A name is not proof of trading. Do not ignore an explicit stop, either.
    if name not in (None, ""):
        _check(isinstance(name, str) and name.isprintable()
               and not re.search("停牌|临停|暂停交易|暂停上市|halted|suspended", name, re.I),
               "报价标识停牌")


def _eastmoney(row):
    # The clist market number is essential: 000001 alone could be an index.
    _check(isinstance(row, dict) and all(re.fullmatch(r"f[0-9]+", k) for k in row)
           and isinstance(row["f12"], str) and type(row["f13"]) in (int, str)
           and str(row["f13"]) in ("0", "1"), "证券市场缺失")
    _no_halt(row.get("f14"))
    exchange = "SH" if str(row["f13"]) == "1" else "SZ"
    seconds = row["f124"]
    _check(type(seconds) in (int, str) and re.fullmatch("[0-9]{10}", str(seconds)), "缺逐股报价秒")
    at = datetime.fromtimestamp(int(seconds), CHINA)
    return (exchange + ":stock:" + row["f12"], at, row["f2"], row["f18"], row["f3"],
            row.get("f4"), row["f5"], row["f6"], row.get("f15"), row.get("f16"), row.get("f17"),
            row.get("f14"), row.get("f8"))


def _text_row(kind, raw):
    match = _WIRE[kind].fullmatch(raw.decode("gb18030").strip())
    _check(match, "行情原行格式无效")
    market, code, data = match.groups()
    entity = market.upper() + ":stock:" + code
    if kind == "tencent-quote":
        f = data.split("~")
        _check(len(f) >= 46 and f[2] == code, "腾讯原件证券或字段不符")
        _no_halt(f[1])
        at = _local_stamp(f[30], "%Y%m%d%H%M%S")
        return entity, at, f[3], f[4], f[32], f[31], f[6], f[37], f[33], f[34], f[5], f[1], f[38]
    f = data.split(",")
    # Restrict this decoder to the 33-column, 00-suffix wire variant.
    _check(len(f) == 33 and f[32] == "00", "新浪报价行版本不符")
    _no_halt(f[0])
    at = _local_stamp(f[30] + " " + f[31], "%Y-%m-%d %H:%M:%S")
    return entity, at, f[3], f[2], None, None, f[8], f[9], f[4], f[5], f[1], f[0], None


def _yuan(value):
    price = _price(_reported_number(value))
    _in_units(price, 100)
    return price


def _trade(kind, row, wanted, received, phase, ttl):
    values = _eastmoney(row) if kind == "eastmoney-clist" else _text_row(kind, row)
    entity, stamp, last, prior, pct, delta, volume, amount, high, low, opening, name, turn = values
    _check(entity in wanted and _STOCK.fullmatch(entity) and stamp.date() == received.date()
           and market_phase(stamp) == phase and stamp <= received, "证券或逐股报价时刻不符")
    end = min(stamp + ttl, phase_end(stamp))
    _check(received < end, "收件时报价已失效")
    price, previous = _yuan(last), _yuan(prior)
    change = Fraction(price) - Fraction(previous)
    if delta not in (None, "", "-"):
        _check(Fraction(_reported_number(delta)) == change, "涨跌额冲突")
    if kind != "sina-quote":
        reported = Fraction(_reported_number(pct))
        _check((reported * 100).denominator == 1 and
               abs(reported - change * 100 / Fraction(previous)) <= Fraction(1, 200), "涨跌幅冲突")

    # Never expose inferred share counts/amounts. Whole lots can hide odd shares
    # and Tencent's displayed amount is in ten-thousands of yuan.
    qty = _in_units(_reported_number(volume), 1)
    cash = Fraction(_price(_reported_number(amount)))
    _check(0 < qty < 2**53, "缺实际成交")
    tx = kind == "tencent-quote"
    lot = 1 if kind == "sina-quote" or (tx and entity.startswith("SH:stock:688")) else 100
    scale = 10000 if tx else 1
    _check(cash * scale + scale >= max(Fraction(price), Fraction(qty * lot - lot + 1, 100)),
           "累计金额不可能覆盖实际成交股数")
    bounds = [price]
    if opening not in (None, "", "-"):
        bounds.append(_yuan(opening))
    if low not in (None, "", "-"):
        floor = _yuan(low)
        _check(floor <= min(bounds) and Fraction(floor) * (qty * lot - lot + 1) <= cash * scale + scale,
               "最低价与成交冲突")
    if high not in (None, "", "-"):
        ceiling = _yuan(high)
        _check(ceiling >= max(bounds) and Fraction(ceiling) * (qty * lot + lot - 1) >= cash * scale - scale,
               "最高价与成交冲突")
    # Retain the published units, never promote rounded lots to exact shares.
    detail = dict(name=name, volume=qty, volume_unit="share" if lot == 1 else "lot",
                  amount=_reported_number(amount), amount_unit="wan_cny" if tx else "CNY")
    for key, value in (("open_cny", opening), ("high_cny", high), ("low_cny", low), ("turnover_pct", turn)):
        if value not in (None, "", "-"):
            detail[key] = _reported_number(value)
            _check(detail[key] >= 0, "原始价格或换手率符号冲突")
    return entity, stamp, end, price, previous, detail


def packets(format_name, raw: bytes, entities, day, batch_id, source, upstream, received,
            valid_seconds) -> list[dict | None]:
    """Keep conflicting prints for the shared timeline. None marks a rejected row."""
    if isinstance(received, str):
        received = parse_timestamp(received)
    _check(isinstance(received, datetime) and received.utcoffset() is not None
           and isinstance(raw, bytes) and raw and isinstance(entities, (list, tuple))
           and all(isinstance(e, str) for e in entities) and entities
           and type(valid_seconds) is int and 0 < valid_seconds <= 86400
           and all(_text(s) for s in (batch_id, source, upstream))
           and format_name in ("eastmoney-clist", *_WIRE), "原始报价参数无效")
    received = received.astimezone(CHINA)
    _check(received.date().isoformat() == day and not _scheduled_closure(received.date()), "收件交易日不符")
    phase = market_phase(received)
    if phase not in ("上午连续竞价", "下午连续竞价"):
        return []
    wanted, ttl = set(entities), timedelta(seconds=valid_seconds)
    digest, receipt = sha256(raw).hexdigest(), _utc(received)
    rows = (_clist(raw) if format_name == "eastmoney-clist" else
            (v for v in re.split(rb"[;\r\n]+", raw) if v.strip()))
    result = []
    for row in rows:
        try:
            entity, at, end, price, prior, detail = _trade(format_name, row, wanted, received, phase, ttl)
        except (ArithmeticError, IndexError, KeyError, TypeError, ValueError):
            result.append(None)
            continue
        payload = dict(entity_id=entity, trade_date=day, batch_id=batch_id, upstream=upstream,
                       evidence_ref=digest, valid_until=_utc(end), phase=phase, kind="trade",
                       price_cny_unadjusted=price, reference_close_cny=prior, trade_detail=detail)
        result.append(dict(schema_version=0, entity_id=entity, source=source, source_time=at.isoformat(),
                           received_time=receipt, quality="available", payload=payload))
    return result

# These two official return shapes do not contain a per-security source
# timestamp. They are confined to the scheduler's local display receipt.
# Never make v0 observations, reset a timed quote or derive a trading date.
class BasicRows(NamedTuple):
    received: datetime
    rows: dict
    rejected: int


def _basic_price(value, reference, stock):
    price, prior = _yuan(value), _yuan(reference)
    _check(stock["tradable"] and stock["trade_status"] == "active"
           and prior == stock["reference_close_cny"]
           and stock.get("limit_down_cny", price) <= price <= stock.get("limit_up_cny", price),
           "基础报价与名册、状态或适用前收不一致")
    return price, prior


def _reported_summary(price, prior, lots):
    from .market import _change, _percent
    _check(0 < lots < 2**53, "基础观察缺实报手数")
    return dict(value=str(price), reference=str(prior), pct=_percent(_change(price, prior)), volume_lots=lots)


def _summary(stock, code, price, prior, lots):
    return dict(_reported_summary(price, prior, lots), entity_id=code, name=stock["name"])


_AK_SPOT = frozenset(("序号", "代码", "名称", "最新价", "涨跌幅", "涨跌额", "成交量", "成交额", "振幅",
                      "最高", "最低", "今开", "昨收", "量比", "换手率", "市盈率-动态", "市净率", "总市值",
                      "流通市值", "涨速", "5分钟涨跌", "60日涨跌幅", "年初至今涨跌幅"))


def _reported_range(low_value, high_value, open_value, price, lots, amount):
    low, high, opening = map(_yuan, (low_value, high_value, open_value))
    _check(low <= min(price, opening) <= max(price, opening) <= high
           and Fraction(low)*(lots*100-99) <= amount <= Fraction(high)*(lots*100+99),
           "基础观察高低价与量额冲突")
    return low, high


def _range_limits(stock, low, high):
    _check(stock.get("limit_down_cny", low) <= low and stock.get("limit_up_cny", high) >= high,
           "基础观察高低价与名册限制冲突")


def _basic_range(low_value, high_value, open_value, price, stock, lots, amount):
    _range_limits(stock, *_reported_range(low_value, high_value, open_value, price, lots, amount))


def _ak_summary(raw, stock, entity):
    _check(raw.keys() <= _AK_SPOT, "基础观察存在未绑定字段")
    _check(raw["名称"] == stock["name"], "名称与名册不符")
    _no_halt(raw["名称"])
    price, prior = _basic_price(raw["最新价"], raw["昨收"], stock)
    pct, delta = (_reported_number(raw[k]) for k in ("涨跌幅", "涨跌额"))
    change = Fraction(price) - Fraction(prior)
    _check(Fraction(delta) == change and abs(Fraction(pct) - change*100/Fraction(prior)) <= Fraction(1, 200),
           "基础观察涨幅或涨跌额冲突")
    lots = _in_units(_reported_number(raw["成交量"]), 1)
    result = _summary(stock, entity, price, prior, lots)
    amount = _price(_reported_number(raw["成交额"]))
    _basic_range(raw["最低"], raw["最高"], raw["今开"], price, stock, lots, amount)
    _check((Fraction(pct)*100).denominator == 1, "原报涨幅精度不符")
    result.update(pct=f"{pct:+.2f}", amount_cny=str(amount))
    for key, label in (("turnover_pct", "换手率"), ("volume_ratio", "量比"), ("speed_raw", "涨速"),
                       ("total_cap_cny", "总市值"), ("float_cap_cny", "流通市值")):
        if raw.get(label) not in (None, "", "-"):
            value = _reported_number(raw[label])
            _check(key == "speed_raw" or value > 0 or value == 0 and key in ("turnover_pct", "volume_ratio"),
                   "基础观察数值无效")
            result[key] = str(value)
    if {"total_cap_cny", "float_cap_cny"} <= result.keys():
        _check(Decimal(result["float_cap_cny"]) <= Decimal(result["total_cap_cny"]), "市值口径冲突")
    return result


def tq_unreported(route):
    # A terminal build is not an SDK version. This explicit status is only
    # valid for the fixed, display-only get_pricevol contract.
    return (route.get("format") == "tdx-tq-pricevol" and route.get("source") == "tdx-tq"
            and route.get("upstream") == "tdx" and route.get("version") == "TQ模块版本未回报")


_DAY = {"tdx-tq-day": "tdx", "akshare-day-em": "eastmoney"}
_CLOSE = {"sse-close": "sse", "szse-close": "szse", "baostock-day": "baostock", **_DAY}


def _tq_request(wire, entities, request_id, day, fields=None):
    # Only enumerated local read operations. No free-form client commands.
    _check(isinstance(entities, list) and entities and len(entities) == len(set(entities))
           and all(re.fullmatch(r"(?:SH:stock:(?:60[0-9]|688)|SZ:stock:(?:00|30)[0-9])[0-9]{3}", e)
                   for e in entities), "通达信请求须为已核实的沪深 A 股")
    codes = [e[-6:]+"."+e[:2] for e in entities]
    if wire == "tdx-tq-more":
        _check(len(codes) <= 100 and fields and set(fields) <= TQ_MORE.keys(),
               "通达信扩展字段或数量超过本机可核验范围")
        return dict(id=request_id, method="get_more_info_batch", params=dict(
            stock_list=codes, field_list=["HqDate", *fields], return_df=False))
    if wire == "tdx-tq-day":
        _check(len(codes) <= 100, "日线单批超过本机可核验范围")
        return dict(id=request_id, method="get_market_data", params=dict(
            stock_list=codes, count=1, period="1d", end_time=day.replace("-", ""),
            dividend_type="none", fill_data=False))
    _check(wire == "tdx-tq-pricevol", "未核准的通达信本机取数类型")
    return dict(id=request_id, method="get_pricevol", params=dict(stock_list=codes))


def _tq_result(data, expected, route):
    _check(isinstance(data, dict) and data.get("id") == expected and type(data["id"]) is int,
           "通达信本机请求与返回不匹配")
    error = data.get("error")
    # A JSON-RPC error can arrive over HTTP 200. Only the exact unsupported
    # method response, with no payload of any kind, can drop this supplement.
    if (route.get("format") == "tdx-tq-more" and data.keys() - {"jsonrpc"} == {"id", "error"}
            and data.get("jsonrpc", "2.0") == "2.0" and isinstance(error, dict)
            and error.keys() - {"data"} == {"code", "message"} and error.get("data") is None
            and type(error["code"]) is int and error["code"] == -32601 and _text(error["message"])):
        raise TQMethodUnavailable("通达信未提供可选补数接口")
    _check(not error and isinstance(data.get("result"), dict), "通达信本机请求与返回不匹配")
    result = data["result"]
    if (route.get("format") == "tdx-tq-more" and isinstance(result.get("ErrorId"), str)
            and result["ErrorId"] not in ("", "0") and result.get("Value") in (None, {})
            and result.keys() <= {"ErrorId", "ErrorInfo", "ErrorMsg", "Value"}):
        # This optional operation returned only a client error. A malformed
        # or contradictory data-bearing response must still fail validation.
        raise ConnectionRefusedError("通达信未提供本次扩展字段")
    _check(tq_success(result, route) and result.get("has_more", False) is False,
           "通达信本机返回失败或仍有分页")
    return result.get("Value", result)


def tq_success(item, route):
    error = item.get("ErrorId", "0")
    return error == "0" or (tq_unreported(route) and type(error) is int and error == 0)


def check_pricevol(route, data, *, entity):
    """Check a single raw get_pricevol row, without asserting a trading date or master."""
    _check(isinstance(route, dict) and route.get("format") == "tdx-tq-pricevol"
           and (tq_unreported(route) or isinstance(route.get("version"), str)
                and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", route["version"]))
           and isinstance(entity, str) and _STOCK.fullmatch(entity), "通达信价量格式、版本或证券不符")
    code = entity[-6:] + "." + entity[:2]
    _check(isinstance(data, dict) and data.keys() == {code}, "通达信价量须为请求的单只证券")
    item = data[code]
    # Amount has no verified unit. An echoed identity must agree with its key.
    optional = {"Zaf", "ErrorId"}
    if tq_unreported(route):
        optional.update({"Code", "Amount"})
    _check(isinstance(item, dict) and item.keys() - optional == {"Now", "LastClose", "Volume"}
           and item.get("Code", code) == code and tq_success(item, route), "通达信本地价量字段不符")
    price, prior = _yuan(item["Now"]), _yuan(item["LastClose"])
    result = _reported_summary(price, prior, _in_units(_reported_number(item["Volume"]), 1))
    if item.get("Zaf") not in (None, ""):
        pct = _reported_number(item["Zaf"])
        _check((Fraction(pct)*100).denominator == 1 and abs(Fraction(pct) -
                   100*(Fraction(price)/Fraction(prior) - 1)) <= Fraction(1, 200),
               "通达信涨幅口径不符")
        result["pct"] = f"{pct:+.2f}"
    return result


def basic_rows(route, data, raw, stocks, requested, received):
    """Identify each returned row before it may enter the observation-only display."""
    fmt = route["format"]
    ak = fmt == "akshare-spot-em"
    _check(ak or fmt == "tdx-tq-pricevol", "基础观察类型不符")
    by_code = {}
    if ak:
        _check(isinstance(data, list), "需要原快照逐行记录")
        for entity in stocks:
            if _STOCK.fullmatch(entity):
                code = entity[-6:]
                by_code[code] = None if code in by_code else entity
        items = ((item.get("代码"), item) if isinstance(item, dict) else (None, None) for item in data)
    else:
        _check(isinstance(data, dict), "本地价量须按证券代码返回")
        by_code = {key[-6:]+"."+key[:2]: key for key in requested if _STOCK.fullmatch(key)}
        items = data.items()
    output, conflicts = {}, set()
    digest = sha256(raw).hexdigest()
    rejected = 0
    for code, item in items:
        entity = by_code.get(code) if isinstance(code, str) else None
        if not entity or entity in conflicts:
            # A whole-market AKShare table can include other venues. They
            # cannot extend the authorized universe or change its denominator.
            rejected += int(not ak or not isinstance(code, str) or not re.fullmatch("[0-9]{6}", code))
            continue
        try:
            stock = stocks[entity]
            if ak:
                result = _ak_summary(item, stock, entity)
            else:
                result = check_pricevol(route, {code: item}, entity=entity)
                _basic_price(item["Now"], item["LastClose"], stock)
                result.update(entity_id=entity, name=stock["name"])
                if item.get("Zaf") in (None, ""):
                    result["pct_basis"] = "按现价与适用前收计算"
            result.update(received_time=_utc(received), source=route["source"], version=route["version"],
                          origin=digest, display_until=_utc(min(phase_end(received),
                              received + timedelta(seconds=route["valid_seconds"]))))
            _check(entity not in output or output[entity] == result, "同股基础回包有不同数值")
        except (ArithmeticError, KeyError, TypeError, ValueError):
            output.pop(entity, None)
            conflicts.add(entity)
            rejected += 1
        else:
            output[entity] = result
    return BasicRows(received, output, rejected)


def hint_code(entities):
    # The free reply need not echo a code. Never assign an array of days
    # to a batch of symbols by position.
    _check(isinstance(entities, list) and len(entities) == 1 and isinstance(entities[0], str)
           and _STOCK.fullmatch(entities[0]), "低频观察仅接受一只沪深证券")
    key = entities[0]
    return key[:2].lower() + key[-6:]


def _low_frequency_quote(body, key, stock, day):
    code = hint_code([key])
    rows = body["data"]
    _check(body.get("code", code) == code and isinstance(rows, list) and 1 <= len(rows) <= 30,
           "低频报价市场代码、数量或记录格式不符")
    previous = None
    for row in rows:
        date = _local_stamp(row["date"], "%Y-%m-%d").date()
        _check(row.get("code", code) == code and (not previous or date < previous),
               "低频报价证券不一致、日期乱序或重复")
        previous = date
    row = rows[0]
    _check(row["date"] == day and row.keys() <= {"date", "code", "open", "last", "high", "low",
                                                 "volume", "amount", "turnover"},
           "低频报价缺当日原报或字段有歧义")
    # This feed has no reference close. Only the dated master knows the
    # applicable reference, which may differ from yesterday's last print.
    price, prior = _basic_price(row["last"], stock["reference_close_cny"], stock)
    result = _summary(stock, key, price, prior, _in_units(_reported_number(row["volume"]), 1))
    amount = _price(_reported_number(row["amount"]))
    _basic_range(row["low"], row["high"], row["open"], price, stock, result["volume_lots"], amount)
    if row.get("turnover") not in (None, "", "-"):
        pct = _reported_number(row["turnover"])
        _check(pct >= 0, "低频换手率不可为负")
        result["turnover_pct"] = str(pct)
    return dict(result, trade_date=day, amount_cny=str(amount), pct_basis="按当日名册适用前收与观察价计算")


def _distribution(body, day):
    items = body["structured"]
    _check(isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict),
           "涨跌分布缺少唯一的结构化汇总")
    row = items[0]
    tables = body.get("tables", [])
    _check(isinstance(tables, list) and all(isinstance(t, list) for t in tables)
           and sum(map(len, tables)) <= 30, "涨跌分布超出免费单次范围")
    names = (("up", "上涨"), ("down", "下跌"), ("flat", "平盘"), ("halted", "停牌"),
             ("upper", "涨停"), ("lower", "跌停"))
    counts = {}
    for field, name in names:
        value = row[name]
        _check(isinstance(value, str) and re.fullmatch(r"0|[1-9][0-9]{0,5}", value), "涨跌分布家数不符")
        counts[field] = int(value)
    _check(counts["up"] + counts["flat"] + counts["down"] > 0
           and counts["upper"] <= counts["up"] and counts["lower"] <= counts["down"],
           "涨跌分布与涨跌停家数不符")
    date_keys = ("date", "日期", "交易日")
    _check(row.keys() <= {*(name for _, name in names), "上涨占比", *date_keys}, "涨跌分布字段有歧义")
    dates = [item[k] for item in (body, row) for k in date_keys if k in item]
    for table in tables:
        for other in table:
            _check(isinstance(other, dict) and all(name not in other or other[name] == row[name]
                                                   for _, name in names)
                   and ("上涨占比" not in other or other["上涨占比"] == row.get("上涨占比"))
                   and all(other[k] == day for k in (*date_keys, "trade_date") if k in other),
                   "涨跌分布汇总互相矛盾")
    _check(all(d == day for d in dates), "涨跌分布原报日期不符")
    return dict(counts, trade_date=day if dates else None)


def read_hint(endpoint, body, raw, received, day, *, entity=None, stock=None):
    """Low-frequency observation only. Never emit timed quotes or market-risk evidence."""
    fields = {"ok", "endpoint", "tier", "tier_name", "elapsed_ms", "source", "data", "stale", "degraded", "date"}
    fields.update({"code"} if endpoint == "quote" else {"structured", "tables", "日期", "交易日"})
    _check(endpoint in ("quote", "changedist") and isinstance(body, dict) and body.keys() <= fields
           and body.get("ok") is True
           and body.get("endpoint") == endpoint and body.get("tier") == "free"
           and ("tier_name" not in body or isinstance(body["tier_name"], str)
                and 0 < len(body["tier_name"]) <= 128 and body["tier_name"].isprintable())
           and body.get("stale", False) is False and body.get("degraded", False) is False
           and body.get("date", day) == day and received.astimezone(CHINA).date().isoformat() == day
           and not _scheduled_closure(received.astimezone(CHINA).date())
           and market_phase(received) in ("上午连续竞价", "下午连续竞价"), "低频观察已降级、过期或无效")
    if endpoint == "quote":
        result = _low_frequency_quote(body, entity, stock, day)
    else:
        result = _distribution(body, day)
    return dict(result, source="AShareAPI", version="v1", received_time=_utc(received),
                origin=sha256(raw).hexdigest(), display_until=_utc(min(phase_end(received),
                    received + timedelta(minutes=5))))
