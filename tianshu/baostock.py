"""BaoStock daily CSV evidence only. Dates are not quote timestamps.

PyPI 0.8.8 return table and 0.9.4 demo_daily_k_4_AStock.py. The caller
owns authorization, the dated security universe, calendar and raw receipt.
No login, download, inferred exchange reference or real-time eligibility.
"""

import csv
import io
import re
from collections.abc import Collection
from datetime import date
from fractions import Fraction

from tools.verify_daily import STOCK, _in_units, _price, _reported_number
from .auto_close import EvidenceConflict
from .facts import _check, _scheduled_closure


_REQUIRED = frozenset("date code open high low close preclose volume amount adjustflag tradestatus".split())
_RATIOS = ("peTTM", "pbMRQ", "psTTM", "pcfNcfTTM")
_FIELDS = _REQUIRED | {"turn", "isST", "pctChg", *_RATIOS}
_CODE = re.compile(r"(?:sh\.(?:60[0-9]|688)|sz\.(?:00|30)[0-9])[0-9]{3}")


def _bar(row, day, requested):
    code = row["code"]
    entity = code[:2].upper() + ":stock:" + code[3:]
    _check(_CODE.fullmatch(code) and entity in requested, "日线证券不是所请求的沪深 A 股")
    _check(row["date"] == day and row["adjustflag"] == "3" and row["tradestatus"] == "1",
           "日线日期、未复权标记或交易状态不符")
    opening, high, low, close, prior = prices = tuple(
        _price(_reported_number(row[k])) for k in ("open", "high", "low", "close", "preclose"))
    for value in prices:
        _in_units(value, 100)
    _check(low <= min(opening, close) <= max(opening, close) <= high, "日线价格区间冲突")
    shares = _in_units(_reported_number(row["volume"]), 1)
    amount = _reported_number(row["amount"])
    _in_units(amount, 1000)
    _check(0 < shares < 2**53 and Fraction(low)*shares <= amount <= Fraction(high)*shares,
           "日线成交股数、人民币元金额或价格区间冲突")

    turn = _reported_number(row["turn"]) if row.get("turn") else None
    _check(turn is None or turn >= 0, "日线换手率不能为负")
    st = row.get("isST", "")
    _check(st in ("", "0", "1"), "日线风险警示标记不符")
    rate = _reported_number(row["pctChg"]) if row.get("pctChg") else None
    if rate is not None:
        exact = (Fraction(close) / Fraction(prior) - 1) * 100
        # Percentage points. Allow half a last place, at most 0.005 points.
        scale = 10 ** max(2, -rate.as_tuple().exponent)
        _check(Fraction(rate) * exact >= 0 and abs(Fraction(rate) - exact) <= Fraction(1, 2*scale),
               "日线涨跌幅与收盘、前收冲突")

    item = dict(entity_id=entity, trade_date=day, source_time=None,
                open_cny=opening, high_cny=high, low_cny=low, close_cny_unadjusted=close,
                reference_close_cny=prior, volume_shares=shares, amount_cny=amount,
                turnover_pct=turn, is_st=None if not st else st == "1")
    # Even unconsumed fields must agree on duplicates.
    extra = tuple(_reported_number(row[k]) if row.get(k) else None for k in _RATIOS)
    return item, (rate, *extra)


def daily_rows(raw: bytes, day: str, entities) -> dict[str, dict]:
    """Read one requested day. Return only present securities, or reject conflicts."""
    _check(isinstance(raw, bytes) and isinstance(day, str) and len(day) == 10,
           "日线原件或日期格式无效")
    session = date.fromisoformat(day)
    _check(session.isoformat() == day and not _scheduled_closure(session), "日期无效或计划休市")
    _check(isinstance(entities, Collection) and entities and all(
        isinstance(k, str) and STOCK.fullmatch(k) for k in entities), "须指定日线证券身份")
    requested = set(entities)
    _check(len(requested) == len(entities), "请求的日线证券重复")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("gbk")
    records = csv.reader(io.StringIO(text, newline=""), strict=True)
    result, extras = {}, {}
    try:
        header = next(records, [])
        offset = int(bool(header) and header[0] in ("", "Unnamed: 0", "index"))
        fields = header[offset:]
        _check(len(set(fields)) == len(fields) and _REQUIRED <= set(fields) <= _FIELDS,
               "日线表头缺项、重复或含未知列")
        for cells in records:
            _check(len(cells) == len(header) and (not offset or re.fullmatch(r"[0-9]+", cells[0])),
                   "日线列数或索引不符")
            item, extra = _bar(dict(zip(fields, cells[offset:], strict=True)), day, requested)
            entity = item["entity_id"]
            if entity in result:
                if result[entity] != item or extras[entity] != extra:
                    raise EvidenceConflict("同股同日日线原件冲突")
            else:
                result[entity], extras[entity] = item, extra
    except csv.Error as exc:
        raise ValueError("日线 CSV 结构无效") from exc
    return result
