"""Read-only, unadjusted A-share charts over the selected frozen decision."""

from calendar import monthrange
from datetime import date, timedelta
from decimal import Decimal, localcontext
from itertools import groupby

from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import CHINA, STOCK, normalized_id
from .facts import _scheduled_closure

MINUTE_PERIODS = {"intraday": 1, "5m": 5, "15m": 15, "30m": 30, "60m": 60}
PERIODS = ("day", "week", "month", "quarter", "year", *MINUTE_PERIODS)
_FIELDS = ("open", "high", "low", "close", "volume", "amount")
_UNITS = {"trade_status": "traded", "currency": "CNY",
          "price_basis": "unadjusted", "volume_unit": "share"}


def _source(name):
    # Older archives may store a request URL instead of a public provider name.
    if not name or not all(c.isalnum() or c in " ._-()（）·" for c in name):
        return "来源详见本机留档"
    return name


def _slot(end):
    """Zero-based trading minute. Both half-days start on a full bucket."""
    local = end.astimezone(CHINA)
    clock = local.hour * 60 + local.minute
    for base, start in ((0, 570), (120, 780)):
        if start < clock <= start + 120 and not (local.second or local.microsecond):
            return base + clock - start - 1
    raise ValueError("分钟结束时刻须在上午或下午交易时段内整分对齐")


def _check_bar(item):
    if not isinstance(item, dict) or item.keys() != {*_FIELDS, "end"}:
        raise ValueError("分钟字段缺失或多余")
    for field in _FIELDS:
        value = item[field]
        if type(value) not in (int, Decimal):
            raise ValueError("分钟量价须为原始数字")
        number = Decimal(value)
        if (not number.is_finite() or number <= 0 or abs(number.as_tuple().exponent) > 256
                or number.adjusted() > 256):
            raise ValueError("分钟数据须为有效成交，缺失时不得填占位值")
    opening, high, low, close, volume, amount = (Decimal(item[k]) for k in _FIELDS)
    if (not low <= opening <= high or not low <= close <= high
            or volume != int(volume) or not low * volume <= amount <= high * volume):
        raise ValueError("分钟价格区间或成交量额冲突")


def validate_minutes(packet, owner, verified, known, replay, *, price, amount=None, bar=None):
    """Bind one authorized v0 export of closed one-minute bars to the stock.

    The caller checks both provider names against the same authorization as
    the close. The raw export remains in the local snapshot, never in the chart.
    """
    validate_observation(packet)
    if packet["quality"] != "available":
        raise ValueError("分钟行情不可用")
    data = packet["payload"]
    identity = {"entity_id", "trade_date", "batch_id"}
    if (data.keys() != identity | _UNITS.keys() | {"upstream", "evidence_ref", "known_at", "bars"}
            or any(data[k] != owner[k] for k in identity)
            or packet["entity_id"] != owner["entity_id"] or not STOCK.fullmatch(packet["entity_id"])
            or any(data[k] != value for k, value in _UNITS.items())):
        raise ValueError("分钟行情身份、日期、批次、交易状态或单位不符")
    normalized_id(data["evidence_ref"])
    for name in (packet["source"], data["upstream"]):
        if set("/?#@").intersection(normalized_id(name)):
            raise ValueError("分钟行情须提供不含请求地址的来源名和上游名")
    source = parse_timestamp(packet["source_time"])
    receipt = parse_timestamp(packet["received_time"])
    available = parse_timestamp(data["known_at"])
    day = date.fromisoformat(data["trade_date"])
    if (day.weekday() >= 5 or source.astimezone(CHINA).date() != day or available.astimezone(CHINA).date() != day
            or not source <= available <= known <= verified or receipt > verified
            or (not replay and receipt > available)):
        raise ValueError("分钟行情来源、接收或可知时刻不符")
    bars = data["bars"]
    if not isinstance(bars, list) or not 1 <= len(bars) <= 240:
        raise ValueError("分钟行情须提供当日已结束的分钟记录")
    output = []
    previous = -1
    # Exact sums and price/volume products over the bounded input ranges.
    with localcontext() as context:
        context.prec = 1040
        for item in bars:
            _check_bar(item)
            end = parse_timestamp(item["end"]).astimezone(CHINA)
            slot = _slot(end)
            if end.date() != day or end > source or slot <= previous:
                raise ValueError("分钟行情跨日、未结束、乱序或重复")
            if slot == 239 and item["close"] != Decimal(price):
                raise ValueError("分钟收市价与日线冲突")
            previous = slot
            output.append({"end": end.isoformat(), **{k: str(item[k]) for k in _FIELDS}})
        limits = bar or {}
        if ((limits.get("high") is not None and max(b["high"] for b in bars) > Decimal(limits["high"]))
                or (limits.get("low") is not None and min(b["low"] for b in bars) < Decimal(limits["low"]))
                or (limits.get("volume") is not None
                    and sum(b["volume"] for b in bars) > Decimal(limits["volume"]))
                or (amount is not None and sum(b["amount"] for b in bars) > Decimal(amount))):
            raise ValueError("分钟行情与日线高低价或量额冲突")
    return {"bars": output, "source": _source(packet["source"]), "source_time": packet["source_time"],
            "received_time": packet["received_time"], "known_at": data["known_at"]}


def _window(day, period):
    if period == "day":
        return day, day
    if period == "week":
        start = day - timedelta(days=day.weekday())
        return start, start + timedelta(days=6)
    months = {"month": 1, "quarter": 3, "year": 12}[period]
    first = 1 + (day.month - 1) // months * months
    last = first + months - 1
    return day.replace(month=first, day=1), day.replace(month=last, day=monthrange(day.year, last)[1])


def _possible_sessions(start, end):
    """Exclude only weekends and published closures already checked at intake."""

    for ordinal in range(start.toordinal(), end.toordinal() + 1):
        day = date.fromordinal(ordinal)
        if not _scheduled_closure(day):
            yield day


def _point(records, *, complete, gap):
    first, last = records[0], records[-1]
    values = dict.fromkeys(_FIELDS)
    values["close"] = last["close"]
    if all(r[k] is not None for r in records for k in ("open", "high", "low")):
        values.update(open=first["open"], high=max((r["high"] for r in records), key=Decimal),
                      low=min((r["low"] for r in records), key=Decimal))
    for field in ("amount", "volume"):
        if all(r[field] is not None for r in records):
            values[field] = str(sum(Decimal(r[field]) for r in records))
    # A daily candle may come from another authorized export. Its close
    # remains bound to the independently checked price in the frozen run.
    if "close_source" in last:
        values.update(close_source=last["close_source"], close_source_time=last["time"],
                      close_received_time=last["close_received_time"])
    return {**values, "time": last["time"], "source_time": last["source_time"],
            "received_time": last["received_time"], "complete": complete,
            "source": "、".join(dict.fromkeys(r["source"] for r in records)),
            "count": len(records), "break_before": gap}


def _minutes(run, row, size, notes):
    packet = row.get("minutes")
    if not packet:
        notes.append("本次留档没有已核准的分钟行情，无法生成分时或分钟线。")
        return []
    bars = packet["bars"]
    source = parse_timestamp(packet["source_time"])
    if (source.astimezone(CHINA).date().isoformat() != run["trade_date"]
            or not source <= parse_timestamp(packet["known_at"]) <= parse_timestamp(run["as_of"])):
        raise ValueError("分钟行情不属于所选交易日或判定时点")
    if len(bars) < 240:
        notes.append(f"仅有 {len(bars)} 个成交分钟，缺口不填补，资料不齐的区间不绘制。")
    points, previous = [], None
    for index, group in groupby(bars, key=lambda b: _slot(parse_timestamp(b["end"])) // size):
        records = [{"time": b["end"], **{k: b[k] for k in _FIELDS},
                    "source": _source(packet["source"]), "source_time": packet["source_time"],
                    "received_time": packet["received_time"]} for b in group]
        if len(records) == size:
            gap = previous is not None and (index != previous + 1 or index * size == 120)
            points.append(_point(records, complete=True, gap=gap))
            previous = index
    return points


def _history(runs, target, entity):
    """Use one consecutive identity for prices, adjustment factors and markers."""
    matches = [r for r in target["rows"] if r["entity_id"] == entity]
    if len(matches) != 1:
        raise ValueError("所选证券未唯一对应当前批次")
    selected, = matches
    cutoff = parse_timestamp(target["as_of"])
    history = [(run, row) for run in runs if run["mode"] == target["mode"]
               and run["trade_date"] <= target["trade_date"] and parse_timestamp(run["as_of"]) <= cutoff
               for row in run["rows"] if row["entity_id"] == entity]
    history.sort(key=lambda x: x[0]["trade_date"])
    if (not history or history[-1][0]["trade_date"] != target["trade_date"]
            or len({r["trade_date"] for r, _ in history}) != len(history)):
        raise ValueError("图表历史缺失或同日重复")
    if selected != history[-1][1]:
        raise ValueError("图表与所选判定不一致")
    # A return to the original name does not prove continuity through a rename.
    for index in range(len(history) - 2, -1, -1):
        if history[index][1].get("name") != selected.get("name"):
            return history[index + 1:], True
    return history, False


def _days(observations, period, notes):
    history = {}
    for run, stock in observations:
        day = date.fromisoformat(run["trade_date"])
        stamp = parse_timestamp(stock["source_time"])
        if stamp.astimezone(CHINA).date() != day or stamp > parse_timestamp(run["as_of"]):
            raise ValueError("收盘行情不属于所选交易日或判定时点")
        bar = stock.get("bar") or {}
        close = stock["price"]
        if bar.get("close") is not None and Decimal(bar["close"]) != Decimal(close):
            raise ValueError("图表与核准收盘价冲突")
        source_time = bar.get("source_time") or stock["source_time"]
        bar_time = parse_timestamp(source_time)
        if bar_time.astimezone(CHINA).date() != day or bar_time > parse_timestamp(run["as_of"]):
            raise ValueError("日线量价不属于所选交易日或判定时点")
        history[day] = {**{k: bar.get(k) for k in ("open", "high", "low", "volume")},
                        "close": close, "amount": stock.get("amount"),
                        "time": stock["source_time"], "close_source": _source(stock.get("quote_source", run["source"])),
                        "close_received_time": stock["received_time"],
                        "source": _source(bar.get("source") or stock.get("quote_source", run["source"])),
                        "source_time": source_time,
                        "received_time": bar.get("received_time") or stock["received_time"]}
    points, previous = [], None
    for (start, end), days in groupby(sorted(history), key=lambda d: _window(d, period)):
        days = tuple(days)
        records = [history[d] for d in days]
        # A stray observation on a closed date cannot replace a missing date.
        complete = days == tuple(_possible_sessions(start, end))
        gap = previous is not None and any(_possible_sessions(previous + timedelta(days=1),
                                                             start - timedelta(days=1)))
        points.append(_point(records, complete=complete, gap=gap))
        previous = end
    if any(not p["complete"] or p["break_before"] for p in points):
        notes.append("交易日历或留档覆盖不全，按已记录的交易日汇总，未确认的区间不视为完整收盘。")
    if any(p["open"] is None for p in points):
        notes.append("部分区间缺少完整开盘、最高或最低价，仅展示已核实的收盘点。")
    return points


def chart_series(runs, target_run, entity_id, period):
    """Project one chart from the public view. No data acquisition or backfill."""
    history, truncated = _history(runs, target_run, entity_id)
    return _series(history, period, truncated)


def _series(history, period, truncated):
    if period not in PERIODS:
        raise ValueError("图表周期无效")
    target_run, selected = history[-1]
    notes = ["同一代码的证券名称有变，身份延续待核，仅展示最近连续同名的记录。"] if truncated else []
    with localcontext() as context:
        context.prec = 530
        if period in MINUTE_PERIODS:
            points = _minutes(target_run, selected, MINUTE_PERIODS[period], notes)
        else:
            points = _days(history, period, notes)
        closes = []
        for point in points:
            if point["break_before"] or not point["complete"]:
                closes.clear()
            if point["complete"]:
                closes.append(Decimal(point["close"]))
            for size in (5, 10, 20):
                point[f"ma{size}"] = (str(sum(closes[-size:]) / size) if len(closes) >= size else None)
    return {"entity_id": selected["entity_id"], "period": period, "points": points, "notes": notes,
            "mode": target_run["mode"], "trade_date": target_run["trade_date"], "as_of": target_run["as_of"]}
