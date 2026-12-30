"""Pure mapping of 同花顺 Financial-API contracts. No access to secrets or I/O.

Hithink-Tech-Org/Financial-API @ cb8ea21d0a66863ab5824921a38a34d9c58e534f
docs/api/README.md, docs/api/a-share/{prices,auction}.md.
Use collection.decode for exact numbers. A row is evidence, never a decision.
"""
from datetime import date, datetime, time, timedelta
from fractions import Fraction

from tools.verify_daily import CHINA, STOCK, _in_units, _price, _quote_number
from .facts import _check, _text


BASE = "https://fuyao.aicubes.cn/api/a-share/"
_EPOCH = datetime(1970, 1, 1, 8, tzinfo=CHINA)
_MS = timedelta(milliseconds=1)


class ServiceError(ValueError):
    """A bounded category only. Do not expose provider text or HTTP headers."""
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _date(value):
    _check(isinstance(value, str) and len(value) == 10, "日线日期格式无效")
    d = date.fromisoformat(value)
    _check(value == d.isoformat() and d >= _EPOCH.date(), "日线日期超界")
    return d


def _codes(entities):
    _check(isinstance(entities, (list, tuple)) and entities and all(
        isinstance(k, str) and STOCK.fullmatch(k) for k in entities) and len(set(entities)) == len(entities),
        "同花顺请求必须列明不重复的证券身份")
    return {k[-6:] + "." + k[:2]: k for k in entities}


def request(kind, entities, day, *, start=None, stage=None, batch=False):
    """Build only allowlisted read requests. No implicit all-market traversal."""
    codes = _codes(entities)
    params = {"thscodes": ",".join(codes)}
    end = _date(day)
    _check(type(batch) is bool, "批量标记无效")
    if kind == "daily":
        first = end if start is None else _date(start)
        _check(stage is None and len(codes) <= 10 and first <= end
               and (end.year - first.year, end.month, end.day) < (10, first.month, first.day),
               "日线只支持同一时段、至多十只和十年范围")
        path = "prices/historical-batch"
        if len(codes) == 1 and not batch:
            params = {"thscode": next(iter(codes))}
            path = "prices/historical"
        params.update(interval="1d", adjust="none",
                      start=(datetime.combine(first, time.min, CHINA) - _EPOCH) // _MS,
                      end=(datetime.combine(end, time.max, CHINA) - _EPOCH) // _MS)
        _check(params["start"] >= 0, "日线起点不可早于纪元")
        return BASE + path, params
    _check(start is None and not batch, "快照接口不得指定日线窗口")
    if kind == "snapshot":
        _check(stage is None, "实时快照不接受竞价阶段")
        return BASE + "prices/snapshot", params
    _check(kind == "auction" and stage in (None, "live", "final") and len(codes) <= 100,
           "竞价必须明确阶段且单次至多一百只")
    return BASE + "auction/snapshot", dict(params, stage=stage or "final")


def _envelope(status, payload, *, items=True):
    body = payload if isinstance(payload, dict) else {}
    code = body.get("code")
    if status == 429 or code == 4001:
        raise ServiceError("daily_limited" if body.get("message") == "daily_limited" else "rate_limited")
    if status in (401, 403) or (type(code) is int and 2000 <= code < 3000):
        raise ServiceError("denied")
    if code == 4040:
        raise ServiceError("not_ready")
    if type(code) is int and 1000 <= code < 4000:
        raise ServiceError("not_ready" if code == 3002 else "invalid")
    if (type(status) is int and 500 <= status < 600) or code in (5001, 5002, 5003):
        raise ServiceError("unavailable")
    if not (type(status) is int and status == 200 and type(code) is int and code == 0
            and _text(body.get("request_id")) and isinstance(body.get("message"), str)
            and isinstance(body.get("data"), dict) and (not items or isinstance(body["data"].get("item"), list))):
        raise ServiceError("invalid")
    return body["data"]


def _stamp(ms, received):
    if ms is None:
        return None
    _check(type(ms) is int and 0 <= ms <= (received - _EPOCH) // _MS,
           "同花顺时刻须为非未来的毫秒时间戳")
    return _EPOCH + ms * _MS


def _number(record, field, check=_quote_number):
    value = record.get(field)
    return None if value is None else check(value)


def _prices(record, last):
    fields = dict(open_cny="open_price", high_cny="high_price", low_cny="low_price")
    values = {key: _number(record, name, _price) for key, name in fields.items()}
    volume = record.get("volume")
    shares = None if volume is None else _in_units(volume, 1)
    amount = _number(record, "turnover")
    low, high = values["low_cny"], values["high_cny"]
    _check((amount is None or amount >= 0) and (shares is None or shares < 2**53),
           "量额超出可用范围")
    if None not in (low, high):
        _check(low <= high and all(low <= x <= high for x in (last, values["open_cny"]) if x is not None),
               "同花顺价格区间冲突")
        if None not in (amount, shares):
            _check(Fraction(low) * shares <= amount <= Fraction(high) * shares,
                   "同花顺成交量须为股、成交额须为人民币元，且口径一致")
    return dict(values, volume_shares=shares, amount_cny=amount)


def _daily(result, data, codes, query, received):
    if "thscodes" in query:
        _check(data.get("interval") == "1d" and data.get("adjust") == "none", "周期或不复权口径冲突")
        groups = data["item"]
    else:
        _check(data.get("adjust", "none") == "none" and data.get("interval", "1d") == "1d",
               "周期或不复权口径冲突")
        groups = [{"thscode": query["thscode"], **data}]
    for group in groups:
        entity = _identity(group, codes, result)
        bars = group.get("item")
        _check(isinstance(bars, list) and "timestamp" in group, "日线原件分组不完整")
        ready = _stamp(group["timestamp"], received)
        if not bars:
            _check(ready is None, "空日线不应附带行情时刻")
            result["empty"].append(entity)
            continue
        previous = None
        for i, bar in enumerate(bars):
            _check(isinstance(bar, dict) and bar.get("thscode", group["thscode"]) == group["thscode"],
                   "日线证券身份冲突")
            stamp = _stamp(bar.get("date_ms"), received)
            _check(stamp and query["start"] <= bar["date_ms"] <= query["end"]
                   and (previous is None or previous < stamp.date()), "日线日期越界、乱序或重复")
            previous = stamp.date()
            # date_ms is the date of a bar. Only the newest bar in each
            # series can have an upstream timestamp attributable to it.
            source = None
            if i == len(bars) - 1 and ready:
                _check(ready.date() == previous, "日线最新原件时刻与交易日不符")
                if ready.time() >= time(15):
                    source = ready.isoformat()
            close = _number(bar, "close_price", _price)
            result["items"].append(dict(entity_id=entity, trade_date=previous.isoformat(),
                ready_time=ready.isoformat() if ready and i == len(bars) - 1 else None,
                source_time=source, received_time=received.isoformat(), reference_close_cny=None,
                close_cny_unadjusted=close, **_prices(bar, close)))


def _identity(row, codes, result):
    _check(isinstance(row, dict) and isinstance(row.get("thscode"), str)
           and row["thscode"] in codes, "同花顺响应包含未请求的证券")
    entity = codes[row["thscode"]]
    _check(entity in result["missing"], "同花顺响应重复证券")
    result["missing"].remove(entity)
    return entity


def _single_snapshot(rows, total, codes):
    """A batch maximum belongs to a row only for a consistent singleton."""
    _check(type(total) is int and len(rows) <= total <= len(codes), "快照总数与请求范围不符")
    return len(codes) == total == len(rows) == 1


def _snapshots(result, data, codes, query, day, received):
    auction = "stage" in query
    _check("timestamp" in data, "快照缺少时刻信息")
    total = data.get("total")
    single = _single_snapshot(data["item"], total, codes)
    ready = _stamp(data["timestamp"], received)
    _check(received.date().isoformat() == day and (ready is None or ready.date() == received.date()),
           "快照与请求日期不符")
    result["total"] = total
    if auction:
        # Assembly time is not an exchange timestamp, even for stage=final.
        phase, state = data.get("auction_phase"), data.get("data_status")
        _check(ready and _text(phase) and _text(state) and total == len(data["item"])
               and (phase not in ("live", "final") or phase == query["stage"] or state != "ready"),
               "竞价数量、状态或阶段冲突")
        result.update(auction_phase=phase, data_status=state, assembled_at=ready.isoformat())
    else:
        result["ready_time"] = ready.isoformat() if ready else None
    for record in data["item"]:
        entity = _identity(record, codes, result)
        _check(record.get("ticker") == entity[-6:], "快照市场和代码不一致")
        item = dict(entity_id=entity, trade_date=day, source_time=None, received_time=received.isoformat())
        if auction:
            item.update(name=record.get("name"), open_cny=_number(record, "open_price", _price),
                        auction_price_cny=_number(record, "auction_price", _price),
                        reference_close_cny=_number(record, "pre_close_price", _price),
                        last_cny=_number(record, "last_price", _price))
            _check(item["name"] is None or _text(item["name"]), "竞价简称无效")
            # Keep the vendor's raw units. No guessed lot size, matching
            # state or conversion of auction volume into continuous volume.
            for field in ("auction_pct", "auction_volume", "auction_amount", "auction_unmatched",
                          "auction_turnover_pct", "auction_yesterday_ratio_pct", "auction_volume_ratio",
                          "float_market_cap"):
                num = _number(record, field)
                _check(num is None or field in ("auction_pct", "auction_unmatched") or num >= 0,
                       "竞价量额、换手或市值符号冲突")
                item[field] = num
        else:
            last = _number(record, "last_price", _price)
            prior = _number(record, "prev_price", _price)
            change = _number(record, "price_change")
            pct = _number(record, "price_change_ratio_pct")
            _check(None in (last, prior, change) or Fraction(last) - Fraction(prior) == change,
                   "快照涨跌额与原价前收冲突")
            if None not in (last, prior, pct):
                actual = (Fraction(last) / Fraction(prior) - 1) * 100
                _check(actual * Fraction(pct) >= 0 and abs(actual - Fraction(pct)) <= Fraction(1, 200),
                       "快照涨跌幅与原价前收冲突")
            # The batch timestamp is the latest across all requested
            # instruments. It cannot prove individual quote times.
            if "name" in record:
                _check(record["name"] is None or _text(record["name"]), "快照简称无效")
                item["name"] = record["name"]
            item.update(price_cny_unadjusted=last, reference_close_cny=prior, change_cny=change,
                        change_pct=pct,
                        source_time=ready.isoformat() if single and ready else None,
                        **_prices(record, last))
        result["items"].append(item)


def parse(kind, entities, day, status, payload, received, *, start=None, stage=None, batch=False):
    """Bind a decoded envelope to the authorized request and local receipt."""
    _, query = request(kind, entities, day, start=start, stage=stage, batch=batch)
    _check(isinstance(received, datetime) and received.utcoffset() is not None, "本机实收须有时区")
    received = received.astimezone(CHINA)
    data = _envelope(status, payload)
    codes = _codes(entities)
    result = dict(request_id=payload["request_id"], items=[], missing=set(entities), empty=[])
    if kind == "daily":
        _daily(result, data, codes, query, received)
    else:
        _snapshots(result, data, codes, query, day, received)
    result["missing"] = [key for key in entities if key in result["missing"]]
    return result
