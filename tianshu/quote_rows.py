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

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _in_units, _local_stamp, _price, _reported_number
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
