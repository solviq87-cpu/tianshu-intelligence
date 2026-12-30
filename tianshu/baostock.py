"""BaoStock daily CSV evidence only. Dates are not quote timestamps.

PyPI 0.8.8 return table and 0.9.4 demo_daily_k_4_AStock.py. The caller
owns authorization, the dated security universe, calendar and raw receipt.
No login, download, inferred exchange reference or real-time eligibility.
"""

import csv
import io
import re
from collections.abc import Collection
from datetime import date, time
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


def bind(route, ev, bar, publication, at):
    """A date-only CSV needs separate issuer evidence, bound to its exact bytes."""
    from contracts.observation import parse_timestamp, validate_observation
    from tools.verify_daily import CHINA
    from .facts import _text, _utc

    validate_observation(publication)
    key = ev["entity_id"]
    proof = publication["payload"]
    scope = {k: ev[k] for k in ("entity_id", "batch_id", "trade_date")}
    _check(publication["source"] == route["source"] and publication["quality"] == "available"
           and publication["entity_id"] == key == bar["entity_id"]
           and proof.keys() - {"trading_scope"} == scope.keys() | {"upstream", "raw_sha256", "evidence_ref"}
           and all(proof[k] == v for k, v in scope.items())
           and proof["upstream"] == route["upstream"] and proof["raw_sha256"] == bar["raw_sha256"]
           and _text(proof["evidence_ref"]), "日线发布时间与原件、上游或身份不符")
    stamp = parse_timestamp(publication["source_time"])
    if bar["trade_date"] >= "2026-07-06" or "trading_scope" in proof:
        _check(proof.get("trading_scope") == "full_day" and stamp.astimezone(CHINA).time() >= time(15, 30),
               "待核盘后全日量额统计口径及最终源时刻")
    received = parse_timestamp(bar["received_time"])
    known = max(received, parse_timestamp(publication["received_time"]))
    _check(stamp.astimezone(CHINA).date().isoformat() == bar["trade_date"] and stamp <= received
           and known <= parse_timestamp(ev["known_at"]) <= at, "日线发布时间、收件或可知时刻冲突")
    _check(bar["is_st"] is None or bar["is_st"] is ev["is_st"], "日线警示状态冲突")
    _check(ev.get("amount_unit", "CNY") == "CNY" and ev.get("amount", bar["amount_cny"]) == bar["amount_cny"],
           "日线金额或单位冲突")
    ev.update(amount_unit="CNY", amount=bar["amount_cny"])
    original = dict(schema_version=0, quality="available", entity_id=key, source=route["source"],
                    source_time=publication["source_time"], received_time=bar["received_time"])
    info = dict(scope, upstream=route["upstream"], known_at=_utc(known), evidence_ref=bar["raw_sha256"])
    ohlc = dict(open=bar["open_cny"], high=bar["high_cny"], low=bar["low_cny"],
                close=bar["close_cny_unadjusted"], volume=bar["volume_shares"])
    if "bar" in ev:
        _check(all(ev["bar"]["payload"][k] == v for k, v in ohlc.items()), "日线与已收量价冲突")
    else:
        ev["bar"] = dict(original, payload=dict(info, **ohlc, currency="CNY",
                                                volume_unit="share", price_basis="unadjusted"))
    turn = bar["turnover_pct"]
    if turn is not None:
        measures = ev.setdefault("measurements", {})
        if "turnover_pct" in measures:
            _check(measures["turnover_pct"]["payload"]["turnover_pct"] == turn, "日线与已收换手率冲突")
        elif turn > 0:
            measures["turnover_pct"] = dict(original, payload=dict(info, turnover_pct=turn))
        else:
            _check(ev.get("turnover_pct") in (None, 0) and ev.get("turnover_bp") in (None, 0),
                   "零换手率与原件冲突")
    return dict(original, payload=dict(scope, trade_status="traded", close_cny_unadjusted=ohlc["close"],
                                       reference_close_cny=bar["reference_close_cny"]))
