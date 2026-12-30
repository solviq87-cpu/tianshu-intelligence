"""Normalize a decoded Financial-API Market Dumps row. No I/O, permissions or price authority.

Hithink-Tech-Org/Financial-API cb8ea21d0a66863ab5824921a38a34d9c58e534f,
docs/api/market-dumps.md. Both date fields denote Shanghai calendar dates.
Neither field records when a quote or corporate action became available.
"""

from datetime import time
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from math import isfinite
import re
from urllib.parse import urlsplit

from tools.verify_daily import _in_units, _quote_number
from .facts import _check, _scheduled_closure, _text
from .ths import BASE, _stamp
from .ths_market import _code, _local


KINDS = ("daily-k", "daily-k-10d", "adjustment-factors")
_ACTION = ("dividend_per_share", "per_share_bonus", "allotment_ratio", "allotment_price")
_PRICES = ("open_price", "high_price", "low_price", "close_price")


def validate(grant):
    sizes = {"max_file_bytes", "max_rows", "max_bytes"}
    _check(isinstance(grant, dict) and grant.keys() - {"auto_increment"} == sizes | {
        "kinds", "evidence_ref", "download_host", "use_daily"}
        and _text(grant["evidence_ref"]) and type(grant["use_daily"]) is bool
        and isinstance(grant["kinds"], list) and grant["kinds"]
        and all(k in KINDS for k in grant["kinds"])
        and len(set(grant["kinds"])) == len(grant["kinds"])
        and (not grant["use_daily"] or "daily-k" in grant["kinds"])
        and all(type(grant[k]) is int and 0 < grant[k] < 2**63 for k in sizes),
        "缺导出许可、指定文件种类或容量")
    auto = grant.get("auto_increment", False)
    host = grant["download_host"]
    _check(type(auto) is bool and (not auto or grant["use_daily"] and host is not None
           and "daily-k-10d" in grant["kinds"]), "自动增量须另获近十日、对象域及日线使用许可")
    _check(host is None or isinstance(host, str)
           and re.fullmatch(r"(?:[a-z0-9][a-z0-9-]*\.)+[a-z]{2,}", host)
           and not host.endswith((".local", ".localhost", ".internal"))
           and host != urlsplit(BASE).hostname, "下载域名须经独立核准")


def _decimal(raw):
    if type(raw) is float:
        # Parquet DOUBLE has no decimal scale. Require the shortest round-trip
        # representation and check the published unit separately, without rounding.
        _check(isfinite(raw) and abs(raw) < 2**53, "浮点值精度或范围无效")
        raw = Decimal(str(raw))
    value = Decimal(_quote_number(raw))
    _check(value >= 0, "原始价量或权益字段为负数")
    return value


def normalize(kind, row, received):
    """Return an unadjusted bar or per-share event. Never fill unavailable fields."""
    _check(kind in ("daily-k", "daily-k-10d", "adjustment-factors") and isinstance(row, dict)
           and row.get("currency") == "CNY", "文件类型或币种不符")
    ticker, market = _code(row.get("thscode"), stock=True).split(".")
    is_event = kind == "adjustment-factors"
    at = _stamp(row.get("ex_date_ms" if is_event else "date_ms"), _local(received))
    _check(at and at.time() == time.min and not _scheduled_closure(at.date()),
           "日线或除权日期须为交易日上海零点毫秒")
    item = dict(entity_id=market+":stock:"+ticker, trade_date=at.date().isoformat())
    if is_event:
        _check(row.get("ticker") == ticker and all(k in row for k in _ACTION), "除权代码或原件字段不完整")
        return item | {key: None if row[key] is None else _decimal(row[key]) for key in _ACTION}
    _check(row.get("interval") == "1d" and row.get("adjusted") == "none", "只接受未复权日线")
    opening, high, low, close = prices = tuple(_decimal(row.get(key)) for key in _PRICES)
    _check(0 < low <= min(opening, close) <= max(opening, close) <= high, "不复权日线价格区间冲突")
    for price in prices:
        _in_units(price, 100)
    shares = _in_units(_decimal(row.get("volume")), 1)
    amount = _decimal(row.get("turnover"))
    _in_units(amount, 100)
    _check(shares < 2**53 and Fraction(low)*shares <= amount <= Fraction(high)*shares,
           "成交股数、人民币元金额与高低价冲突")
    return item | dict(open_cny=opening, high_cny=high, low_cny=low, close_cny_unadjusted=close,
                       volume_shares=shares, amount_cny=amount)


def reference(previous_close, action):
    """Theoretical ex-rights comparison only. Never an exchange reference close."""
    if previous_close is None or action is None:
        return None
    _check(isinstance(action, dict), "权益原件无效")
    if any(action.get(key) is None for key in _ACTION):
        return None
    prior = Fraction(_decimal(previous_close))
    dividend, bonus, ratio, cost = (Fraction(_decimal(action[k])) for k in _ACTION)
    _check(prior > 0 and prior > dividend and (not ratio or cost > 0), "除权比较缺少有效前收或配股价")
    value = (prior - dividend + ratio*cost) / (1 + bonus + ratio)
    with localcontext(Context(prec=34)):
        return Decimal(value.numerator)/Decimal(value.denominator)
