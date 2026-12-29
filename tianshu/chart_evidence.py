"""Frozen order books and chart-only price adjustments. Never change a signal."""
from datetime import date, time
from decimal import Context, Decimal, localcontext
from fractions import Fraction

from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import CHINA, _source_id
from .charts import MINUTE_PERIODS, _source, chart_series as _series
from .market import _positive

BASES = ("unadjusted", "forward", "backward")
_BOOK = {"trade_status": "traded", "currency": "CNY", "price_basis": "unadjusted", "volume_unit": "share"}
_FACTOR = {"method", "factor", "base_date", "previous_trade_date", "covered_through",
           "reference_close_cny", "action"}
_PRICES = ("open", "high", "low", "close")
_STATES = {"eligible": "原判入选", "blocked": "原判风险拦截", "observe": "原判观察", "no_match": "原判未入选"}


def _check(ok, message):
    if not ok:
        raise ValueError(message)


def _book(payload, at, bar):
    _check(time(9, 30) <= at < time(11, 30) or time(13) <= at < time(14, 57),
           "五档仅支持连续竞价时段的原始快照")
    _check(all(payload[k] == v for k, v in _BOOK.items()), "五档证券状态或价量单位不符")
    book = {}
    for side in ("bids", "asks"):
        levels = payload[side]
        _check(isinstance(levels, list) and len(levels) == 5, "五档不齐，不补零或推算委托")
        book[side] = []
        previous = None
        for level in levels:
            _check(isinstance(level, dict) and level.keys() == {"price", "volume"}, "委托档位字段不符")
            price, volume = _positive(level["price"]), level["volume"]
            _check(type(volume) is int and 0 < volume < 2**53, "委托量必须为正整数股")
            _check(previous is None or (price < previous if side == "bids" else price > previous),
                   "委托档位顺序冲突或价格重复")
            _check((bar.get("upper_limit") is None or price <= Decimal(bar["upper_limit"]))
                   and (bar.get("lower_limit") is None or price >= Decimal(bar["lower_limit"])),
                   "委托档位超出已核准涨跌停范围")
            book[side].append(dict(price=str(price), volume=volume))
            previous = price
    _check(payload["bids"][0]["price"] < payload["asks"][0]["price"], "连续竞价买卖盘交叉")
    return book


def _adjustment(payload, day, prior):
    from .pipeline import _fingerprint, _scheduled_closure
    base, previous = (date.fromisoformat(payload[k]) for k in ("base_date", "previous_trade_date"))
    factor = _positive(payload["factor"])
    _check(payload["covered_through"] == day and base.isoformat() <= day
           and base.isoformat() == payload["base_date"] and previous.isoformat() < day
           and previous.isoformat() == payload["previous_trade_date"] and not _scheduled_closure(previous),
           "复权基准、前一交易日或覆盖截止不符")
    _check(payload["method"] == "cumulative_ratio" and (base.isoformat() != day or factor == 1)
           and _positive(payload["reference_close_cny"]) == prior
           and payload["action"] in ("none", "dividend", "split", "rights", "combined"),
           "复权方法、基准因子、参考前收或权益事件不符")
    # Link versions without exposing the upstream name or private file reference.
    return dict(factor=str(factor), previous_trade_date=previous.isoformat(), base_date=base.isoformat(),
                trade_date=day, action=payload["action"], series=_fingerprint(
                    [_source_id(payload["upstream"]), payload["base_date"], payload["method"]]))


def validate_chart_evidence(ev, close, verified, known, replay, *, prior, bar=None):
    """The caller authorizes the two sources of each v0 packet before validation."""
    from .pipeline import _bound_payload
    result = {}
    for key in ("book", "adjustment"):
        if key not in ev:
            continue
        packet = ev[key]
        validate_observation(packet)
        _check(packet["quality"] == "available", "盘口或复权证据未核实")
        fields = _BOOK.keys() | {"bids", "asks"} if key == "book" else _FACTOR
        start = close.astimezone(CHINA).replace(hour=9, minute=30) if key == "book" else close
        payload = _bound_payload(packet, ev, ev["entity_id"], fields, start, verified, known, replay)
        stamp = parse_timestamp(packet["source_time"]).astimezone(CHINA)
        _check(stamp.date().isoformat() == ev["trade_date"], "盘口或复权源时刻不属于该交易日")
        values = (_book(payload, stamp.time(), bar or {}) if key == "book"
                  else _adjustment(payload, ev["trade_date"], prior))
        result[key] = values | dict(source=_source(packet["source"]), source_time=packet["source_time"],
                                    received_time=packet["received_time"], known_at=payload["known_at"])
    return result


def _history(runs, target, entity):
    cutoff = parse_timestamp(target["as_of"])
    history = [(run, row) for run in runs if run["mode"] == target["mode"]
               and run["trade_date"] <= target["trade_date"] and parse_timestamp(run["as_of"]) <= cutoff
               for row in run["rows"] if row["entity_id"] == entity]
    history.sort(key=lambda x: x[0]["trade_date"])
    _check(history and history[-1][0]["trade_date"] == target["trade_date"]
           and len({r["trade_date"] for r, _ in history}) == len(history), "图表历史缺失或同日重复")
    selected, = [row for row in target["rows"] if row["entity_id"] == entity]
    _check(selected == history[-1][1], "图表与所选判定不一致")
    return history


def _visible(run, packet):
    source = parse_timestamp(packet["source_time"])
    known = parse_timestamp(packet["known_at"])
    received = parse_timestamp(packet["received_time"])
    return (source.astimezone(CHINA).date().isoformat() == run["trade_date"]
            and source <= known <= parse_timestamp(run["as_of"])
            and source <= received <= parse_timestamp(run.get("verified_at", run["as_of"])))


def _chain(history):
    previous = None
    for run, row in history:
        current = row.get("adjustment")
        if not current:
            return "部分交易日缺少点时复权因子，请切换不复权查看原价。"
        if current["trade_date"] != run["trade_date"] or not _visible(run, current):
            return "复权因子的交易日或原判定时刻不符。"
        if previous:
            old = previous["adjustment"]
            if old["series"] != current["series"] or old["trade_date"] != current["previous_trade_date"]:
                return "复权因子的上游、基准或前一交易日未能连续核实。"
            before, after = Fraction(old["factor"]), Fraction(current["factor"])
            close, reference = Fraction(previous["price"]), Fraction(row["prior"])
            if current["action"] == "none" and (before != after or close != reference):
                return "未披露权益事件，但因子或适用参考前收发生变化。"
            # The approved reference is in CNY. Reconcile at the mainland
            # stock tick (one fen) rather than inferring factors from prices.
            if abs(close * before / after - reference) > Fraction(1, 200):
                return "复权因子比与已核准的参考前收不符。"
        previous = row
    return None


def _adjusted(history, basis, minute):
    anchor = history[-1 if basis == "forward" else 0][1]["adjustment"]["factor"]
    copies = []
    with localcontext(Context(prec=50)):
        for run, row in history:
            factor = Decimal(row["adjustment"]["factor"])

            def adjusted(value):
                return str(Decimal(value) * factor / Decimal(anchor)) if value is not None else None

            def transform(bar):
                return bar | {k: adjusted(bar.get(k)) for k in _PRICES}

            changed = row | {"price": adjusted(row["price"])}
            if row.get("bar"):
                changed["bar"] = transform(row["bar"])
            if minute and row is history[-1][1] and row.get("minutes"):
                packet = row["minutes"]
                changed["minutes"] = packet | {"bars": [transform(b) for b in packet["bars"]]}
            copies.append(run | {"rows": [changed]})
    return copies


def _comparison(run, row):
    group = next((s for s in run.get("market_view", {}).get("sectors", [])
                  if row["entity_id"] in s["members"] and s["name"] == row["sector"]), {})
    context = run.get("context") or {}
    if context:
        cutoff = parse_timestamp(run["as_of"])
        _check(parse_timestamp(context["membership_at"]) <= parse_timestamp(context["known_at"]) <= cutoff,
               "板块或指数对照晚于判定时点")
    return dict(trade_date=run["trade_date"], stock_pct=row["pct"], sector=row["sector"],
                sector_pct=group.get("mean_pct"), count=group.get("count"), size=group.get("size"),
                indexes=[dict(name=s["name"], pct=s["pct"]) for s in context.get("indexes", [])])


def _markers(history):
    markers = []
    for run, row in history:
        day = run["trade_date"]
        # Current post-signal holds must not rewrite the historical marker.
        state = row.get("original_status", row["status"])
        markers.append(dict(trade_date=day, kind="signal", time=run["as_of"], title=_STATES[state]))
        for event in row.get("announcement_evidence", {}).get("events", []):
            if (parse_timestamp(event["published_at"]) <= parse_timestamp(event["known_at"])
                    <= parse_timestamp(run["as_of"])):
                markers.append(dict(trade_date=day, kind="announcement", time=event["known_at"],
                                    published_at=event["published_at"], title=event["title"]))
    return markers


def _averages(points):
    window = []
    with localcontext(Context(prec=530)):
        for point in points:
            if not point["complete"] or point["break_before"]:
                window.clear()
            if point["complete"]:
                window = window[-4:] + [point]
            for field in ("volume", "amount"):
                value = None
                if len(window) == 5 and all(p[field] is not None for p in window):
                    value = str(sum(Decimal(p[field]) for p in window) / 5)
                point[field + "_ma5"] = value


def chart_series(runs, target_run, entity_id, period, basis="unadjusted"):
    """Reuse the same chart grouping after transforming the individual daily prices."""
    _check(basis in BASES, "不支持该价格口径")
    history = _history(runs, target_run, entity_id)
    original = _series(runs, target_run, entity_id, period)
    raw = original["points"]
    minute = period in MINUTE_PERIODS
    selected = history[-1][1]
    result = original
    if basis != "unadjusted":
        reason = _chain(history)
        if reason:
            result = original | {"points": [], "notes": [reason]}
        else:
            copies = _adjusted(history, basis, minute)
            result = _series(copies, copies[-1], entity_id, period)
            result["notes"].append("以所选判定日为前复权基准，后复权以留档首日为基准。成交股数与金额保持原值。")
    if result["points"]:
        for point, actual in zip(result["points"], raw, strict=True):
            point.update({"raw_" + field: actual[field] for field in _PRICES})
        _averages(result["points"])
    fields = ("trade_date", "factor", "base_date", "action", "source", "source_time", "received_time", "known_at")
    factors = [{k: row["adjustment"][k] for k in fields} for run, row in history
               if row.get("adjustment") and row["adjustment"]["trade_date"] == run["trade_date"]
               and _visible(run, row["adjustment"])]
    book = selected.get("book")
    if book and not _visible(target_run, book):
        book = None
    return result | dict(available=bool(result["points"]), basis=basis, book=book,
                         markers=_markers(history[-1:] if minute else history),
                         comparison=_comparison(target_run, selected), adjustments=factors)
