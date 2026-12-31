"""Read-only intraday valuation of the owner's open declarations.

The caller supplies the tracking and session projections from one database
snapshot. Neither the original close, a paper position nor a previous session
is a fallback for a missing current observation.
"""

from collections import defaultdict
from decimal import Decimal, InvalidOperation, localcontext

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _price
from .facts import _simulated_source, _text
from .market import opening_result
from .session import _ALLOWED, RISK_STOP_REASONS, _natural, market_phase
from .session_receipt import signal_key
from .positions import _values


def _day(at):
    return at.astimezone(CHINA).date().isoformat()


def _low_open(quote, recorded, cutoff):
    """A witnessed morning match is a dated fact, never the current price."""
    auction = quote.get("auction") or {}
    if not isinstance(auction, dict) or auction.get("low_open") is not True:
        return False
    try:
        match = auction["matched"]
        at, received, end = (parse_timestamp(match[k]) for k in ("source_time", "received_time", "valid_until"))
        return (recorded <= at <= received <= cutoff and received < end and _day(at) == _day(cutoff)
                and market_phase(at) in _ALLOWED["matched"]
                and _text(match["source"]) and not _simulated_source(match["source"])
                and opening_result(_price(Decimal(match["price"])), _price(Decimal(quote["prior"])))["low_open"])
    except (KeyError, TypeError, ValueError, ArithmeticError):
        return False


def _warnings(quote, session, declaration, now):
    """Risk evidence must belong to the current declaration, watch or holding."""
    day, phase = session["trade_date"], session.get("phase")
    try:
        cutoff, checked = (parse_timestamp(session[k]) for k in ("as_of", "checked_at"))
        effective, known, recorded = (parse_timestamp(declaration[k]) for k in ("effective_at", "known_at", "recorded_at"))
        if not (effective <= known <= recorded <= cutoff <= checked <= now and _day(cutoff) == day
                and market_phase(cutoff) == phase == market_phase(now)):
            return
        if quote.get("source_time"):
            stamp = parse_timestamp(quote["source_time"])
            if not (recorded <= stamp <= parse_timestamp(quote["received_time"]) <= cutoff and _day(stamp) == day):
                return
    except (KeyError, TypeError, ValueError):
        return
    if _low_open(quote, recorded, cutoff):
        yield "实际撮合低于当日适用前收"
    if warning := _selection_warning(quote, session, recorded, cutoff, checked, now):
        yield warning
    elif stop := quote.get("risk_stop"):
        # A market or sector veto may cover a holding outside the shortlist.
        # Its knowledge time can precede that stock's observed price.
        try:
            known, source, seen = (parse_timestamp(stop[k]) for k in ("known_at", "source_time", "checked_at"))
            if (stop["entity_id"] == quote["entity_id"] and stop["trade_date"] == day
                    and _day(source) == _day(known) == _day(seen) == day
                    and recorded <= min(source, known) and max(source, known) <= min(cutoff, seen)
                    and seen <= checked and isinstance(stop["reasons"], list)):
                yield from dict.fromkeys(r for r in stop["reasons"] if isinstance(r, str) and r in RISK_STOP_REASONS)
        except (KeyError, TypeError, ValueError):
            return


def _selection_warning(quote, session, recorded, cutoff, checked, now):
    """Use only verified decisions. A change of price cannot lift a hard veto."""
    day, phase, entity = session["trade_date"], session["phase"], quote["entity_id"]

    key = signal_key(day, entity, phase)
    signal = max((s for s in quote.get("intraday_signals") or () if isinstance(s, dict) and s.get("signal_id") == key
                  and s.get("phase") == phase and _natural(s.get("version")) and s["version"]),
                 key=lambda s: s["version"], default=None)
    warning = None
    if signal:
        try:
            first, at, end = (parse_timestamp(signal[k]) for k in ("first_at", "known_at", "expires_at"))
            if (recorded <= first <= at <= checked <= now < end and _day(first) == day
                    and market_phase(first) == market_phase(at) == phase):
                if signal["formal"] is True and signal["state"] == "有效":
                    return None
                if signal["formal"] is False and signal["state"] == "风险撤回":
                    return "盘中信号因风险撤回"
                if signal["formal"] is False and signal["state"] == "已撤回":
                    warning = "盘中信号已撤回"
                if signal["formal"] is False and signal["state"] == "暂停待核" and not quote.get("risk_stop"):
                    warning = "盘中信号暂停待核"
        except (KeyError, TypeError, ValueError):
            pass

    for screen in quote.get("screens") or ():
        if (not isinstance(screen, dict) or screen.get("phase") != phase or "signal_id" in screen
                or not _natural(screen.get("rank")) or not screen["rank"]
                or not isinstance(screen.get("confirmation"), dict)
                or screen["confirmation"].get("status") != "blocked"):
            continue
        for scope in session.get("screens") or ():
            try:
                if (any(scope[k] != screen[k] for k in ("phase", "version", "name"))
                        or scope["captured_at"] != screen["latest_at"]
                        or scope["order"][screen["rank"]-1] != entity):
                    continue
                at, seen, end = (parse_timestamp(scope[k]) for k in ("captured_at", "checked_at", "valid_until"))
                if (recorded <= at <= cutoff and at <= seen <= checked <= now < end
                        and _day(at) == day and market_phase(at) == phase):
                    return "盘中筛选风险拦截"
            except (IndexError, KeyError, TypeError, ValueError):
                continue
    return warning


def _reading(row, item, session, readings, now):
    position = item["position"]
    if position.get("unmatched_name"):
        return "持仓申报名称与收盘名册不一致"
    if position["status"] != "held":
        return "持仓状态待核"
    if not session or session.get("unavailable") or session.get("mode") != "intraday":
        return "无可用盘中实收"
    if session.get("trade_date") != _day(now):
        return "非当日盘中观测"
    if not readings:
        return "缺同股盘中观测"
    if len(readings) != 1:
        return "同股盘中观测冲突"
    quote = readings[0]
    if quote.get("name") != item["name"]:
        return "证券名称不一致"
    row["risks"].extend(_warnings(quote, session, position, now))
    status = quote.get("status")
    if status != "观察":
        return "盘中" + status if status in ("暂停", "过期", "冲突", "阶段不符", "风险拦截") else "盘中价格缺失"
    kind = quote.get("kind")
    if kind not in ("trade", "matched"):
        return "缺实际成交或撮合价"
    try:
        cutoff = parse_timestamp(session["as_of"])
        checked = parse_timestamp(session["checked_at"])
        at, received, end = (parse_timestamp(quote[k]) for k in ("source_time", "received_time", "valid_until"))
        if not (at <= received <= cutoff <= checked <= now and _day(at) == _day(now)):
            return "盘中时点或实收记录不符"
        if now >= end:
            return "盘中报价过期"
        if not (market_phase(at) == session["phase"] == market_phase(now) in _ALLOWED[kind]):
            return "非当前交易阶段"
        effective, known, recorded = (parse_timestamp(position[k]) for k in ("effective_at", "known_at", "recorded_at"))
        if not effective <= known <= recorded <= at:
            return "报价与持仓申报时点不符"
        if not _text(quote["source"]) or _simulated_source(quote["source"]):
            return "盘中报价来源不符"
        price = _price(Decimal(quote["price"]) if isinstance(quote["price"], str) else quote["price"])
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return "盘中价格、申报或时点依据不足"

    row["risks"].extend(r for r in quote.get("reasons", ())
                        if r in ("跌停，成交能力未确认", "涨停触及不代表可成交"))
    if not _natural(position["quantity"]) or not position["quantity"]:
        return "申报持仓量待核"
    proof = (session.get("time_proof") or {}).get("valid") is True
    timely = proof and quote.get("timely") is True and quote.get("fresh") is True and checked == now
    row.update(kind=kind, price=str(price), timely=timely, source=quote["source"], source_time=quote["source_time"],
               received_time=quote["received_time"], valid_until=quote["valid_until"])
    if position.get("basis_change"):
        row["sellable_status"] = "权益变动后须重新申报"
        return "持仓与报价口径待核，暂停估值"
    if _day(effective) != _day(now):
        row["sellable_status"] = "申报已跨日，今日可卖量待核"
    elif _natural(position["sellable"]) and position["sellable"] <= position["quantity"]:
        row["sellable"] = position["sellable"]
        row["sellable_status"] = "本人申报可卖量为零" if not position["sellable"] else "仅本人申报，成交能力未确认"
    if timely:
        return "盘中即时"
    if not proof or quote.get("timely") is None or checked != now:
        return "基础观察，时效未核"
    return "基础观察，未达即时要求"


def _quotes(session):
    quotes = defaultdict(list)
    for row in (session or {}).get("rows", []):
        quotes[row["entity_id"]].append(row)
    return quotes


def watch_warnings(items, session, holdings, now):
    """Show a verified risk once per stock, without inferring a position."""
    if (not session or session.get("unavailable") or session.get("mode") != "intraday"
            or session.get("trade_date") != _day(now)):
        return
    shown = {row["signal_id"]: row["risks"] for row in holdings}
    quotes = _quotes(session)
    for item in items:
        watch = item.get("watch")
        if item["mode"] != "daily" or not watch or not watch.get("active") or watch.get("unmatched_name"):
            continue
        rows = quotes[item["entity_id"]]
        if len(rows) != 1 or rows[0].get("name") != item["name"]:
            continue
        risks = [r for r in _warnings(rows[0], session, watch, now) if r not in shown.get(item["signal_id"], ())]
        if risks:
            yield item, risks


def holding_view(items, session, now):
    """Only a complete set of held quantities and valid prices has weights.

    The session's clock proof distinguishes timeliness from price validity.
    Sellable quantities refer only to an explicit same-day declaration.
    """
    if now.utcoffset() is None:
        raise ValueError("持仓估值须使用带时区的本机时刻")
    day = _day(now)
    quotes = _quotes(session)
    rows, inputs, seen = [], [], set()
    for item in items:
        position = item.get("position")
        if item["mode"] != "daily" or not position or position["status"] == "closed":
            continue
        key = item["entity_id"]
        if key in seen:
            raise ValueError("同股持仓重复，无法核对组合")
        seen.add(key)
        risks = []
        if item.get("status") == "blocked":
            risks.append("原收盘判定风险拦截")
        if item.get("expired"):
            risks.append("原收盘判定已过期")
        if item.get("hold"):
            risks.append("关联事件风险拦截" if item["hold"] == "block" else "关联事件待核")
        if position.get("basis_change"):
            risks.append("请核对权益变动后的持仓数量和成本")
        row = dict(signal_id=item["signal_id"], entity_id=key, name=item["name"], kind=None, price=None,
                   source=None, source_time=None, received_time=None, valid_until=None, timely=False, risks=risks,
                   sellable=None, sellable_status="可卖量待核，不从持仓量推算",
                   market_value=None, pnl=None, pnl_pct=None, weight_pct=None)
        row["status"] = _reading(row, item, session, quotes[key], now)
        rows.append(row)
        # _values requires a price for any known quantity. Keep unpriced
        # positions in its denominator check as unresolved, never as zero.
        inputs.append(dict(mode="intraday", trade_date=day, price=row["price"], market_value=None,
                           position=position if row["price"] is not None else {"status": "unknown", "quantity": None}))
    _values(inputs)
    for row, computed in zip(rows, inputs):
        for field in ("market_value", "pnl", "pnl_pct", "weight_pct"):
            row[field] = computed.get(field)
    valued = sum(r["market_value"] is not None for r in rows)
    complete = bool(rows) and valued == len(rows)

    def total(field):
        if complete and all(r[field] is not None for r in rows):
            with localcontext() as context:
                context.prec = 1060
                return str(sum(Decimal(r[field]) for r in rows))
        return None

    return dict(trade_date=day, checked_at=now.isoformat(), total=len(rows), valued=valued, complete=complete,
                timely_count=sum(r["timely"] for r in rows), market_value=total("market_value"),
                pnl=total("pnl"), rows=rows)
