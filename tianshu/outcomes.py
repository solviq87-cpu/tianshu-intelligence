"""Read-only ex-post labels and a separate conditional close-to-close simulation."""

from bisect import bisect_right
from datetime import date, datetime, time, timedelta
from decimal import Context, Decimal, localcontext
from fractions import Fraction

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, STOCK, normalized_id
from .facts import _scheduled_closure, _text
from .chart_evidence import _chain
from .market import _change, _percent, limit_result

_CONDITION = {"entity_id", "trade_date", "source", "evidence_ref", "known_at", "trade_status",
              "corporate_action", "limit", "buyable", "sellable"}
_COSTS = {"buy_bps", "sell_bps", "slippage_bps", "stress_bps"}


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def closing_path(row, first, decision, *, board=None):
    """Describe the interval after the original check, never the day's earlier low.

    These are prices of observed trades, not an execution or a prediction.
    A partial minute crossing the decision cannot certify an exact adverse move.
    """
    at = parse_timestamp(first.get("first_checked_at", first["first_at"])).astimezone(CHINA)
    close = decision.astimezone(CHINA).replace(hour=15, minute=0, second=0, microsecond=0)
    source = parse_timestamp(first["first_source_time"])
    received = parse_timestamp(first.get("first_received_time", first["first_at"]))
    bar = row.get("bar", {})
    price, final = Decimal(first["first_price"]), Decimal(row["price"])
    if not (source.astimezone(CHINA).date() == at.date() == close.date()
            and source <= received <= at < close <= decision and price > 0
            and bar.get("high") and bar.get("low") and Decimal(bar["low"]) <= price <= Decimal(bar["high"])):
        return None
    if first["phase"] == "开盘撮合" and (not bar.get("open") or Decimal(bar["open"]) != price):
        return None
    upper = limit_result(bar)
    direction = "转弱" if final < price else "持平" if final == price else "走强"
    if upper in ("未触板", "触板未封") and final > price:
        direction = "未封板走强"
    result = dict(checked_at=at.isoformat(), close_change_pct=_percent(_change(final, price)),
                  direction=direction, first_seal_after=None, mae_pct=None)
    if board and board.get("first_at"):
        result["first_seal_after"] = parse_timestamp(board["first_at"]) > at
    minute = timedelta(minutes=1)
    expected, boundary = 0, False
    for start, end in ((time(9, 30), time(11, 30)), (time(13), time(15))):
        first_at = max(at, datetime.combine(at.date(), start, CHINA))
        remaining = datetime.combine(at.date(), end, CHINA) - first_at
        if remaining > timedelta():
            slots, partial = divmod(remaining, minute)
            expected += slots
            boundary |= bool(partial)
    # validate_minutes already checks date, slot, ordering, uniqueness and units.
    prices = [Decimal(b["low"]) for b in row.get("minutes", {}).get("bars", ())
              if at <= parse_timestamp(b["end"]) - minute]
    result.update(minutes=len(prices), expected_minutes=expected, partial_first=boundary)
    if prices:
        worst = _percent(_change(min(price, final, *prices), price))
        result["observed_adverse_pct"] = worst
        if len(prices) == expected and not boundary:
            result["mae_pct"] = worst
    return result


def _date(value):
    _check(isinstance(value, str) and date.fromisoformat(value).isoformat() == value, "研究日期格式不符")
    return date.fromisoformat(value)


def _evidence(record, now):
    for key in ("source", "evidence_ref"):
        normalized_id(record[key])
    known = parse_timestamp(record["known_at"])
    _check(known <= now, "不能使用评价时刻以后才获知的证据")
    return known


def _calendar(calendar, now):
    _check(isinstance(calendar, dict) and calendar.keys() == {"source", "evidence_ref", "known_at", "days"}
           and isinstance(calendar["days"], dict), "交易日历证据不完整")
    known = _evidence(calendar, now)
    local = now.astimezone(CHINA)
    cutoff = local.date() - timedelta(days=local.time() < time(15))
    days, segments = [], {}
    previous, segment = None, 0
    for value in sorted(calendar["days"]):
        day, opened = _date(value), calendar["days"][value]
        _check(type(opened) is bool and not (opened and _scheduled_closure(day)),
               "开市标记无效或与已核实的休市安排冲突")
        if day > cutoff:
            continue
        if previous is not None and (day - previous).days != 1:
            segment += 1
        segments[value] = segment
        if opened:
            days.append(value)
        previous = day
    return known, cutoff.isoformat(), days, segments


def calendar_conflict(spec, frozen_days):
    """An explicit closure cannot erase an observed trading day from a holding period."""
    calendar = spec["calendar"]["days"]
    observed = {d for d in frozen_days if d >= spec["start_date"]}
    conflict = min((d for d in observed if calendar.get(d) is False), default=None)
    if conflict is None:
        return False
    # A calendar can extend beyond the last cohort's longest requested label.
    # Missing dates are still handled separately as gaps, never filled from quotes.
    last = max((d for d in observed if d <= spec["end_date"]), default=None)
    if last is None:
        return False
    elapsed = sum(opened for day, opened in calendar.items() if last < day < conflict)
    return elapsed < max(spec["horizons"])


def _conditions(entries, days, now):
    result = {}
    _check(isinstance(entries, list), "交易条件须逐日列明")
    for record in entries:
        _check(isinstance(record, dict) and record.keys() == _CONDITION, "交易条件字段不符")
        entity, day = record["entity_id"], record["trade_date"]
        known = _evidence(record, now)
        _check(isinstance(entity, str) and STOCK.fullmatch(entity) and isinstance(day, str) and day in days
               and known >= datetime.combine(_date(day), time(15), CHINA)
               and (entity, day) not in result, "交易条件的证券、日期或获知时刻冲突")
        _check(record["trade_status"] in ("traded", "suspended", "delisted")
               and record["limit"] in ("up", "down", "none", None)
               and all(type(record[k]) is bool or record[k] is None
                       for k in ("corporate_action", "buyable", "sellable")),
               "交易状态、除权、涨跌停或可成交证据格式不符")
        result[entity, day] = record
    return result


def _fees(values):
    _check(isinstance(values, dict) and values.keys() <= _COSTS, "成本字段不符")
    result = {}
    for name, value in values.items():
        if value is None:
            continue
        _check(type(value) in (Decimal, int) and Decimal(value).is_finite()
               and abs(Decimal(value).as_tuple().exponent) <= 256 and 0 <= value < 10000,
               "成本须为明确的非负基点数字")
        result[name] = Fraction(value) / 10000
    if {"slippage_bps", "stress_bps"} <= result.keys():
        _check(result["slippage_bps"] + result["stress_bps"] < 1, "压力滑点超出可核算范围")
    return result


def _index(runs, mode, now):
    """Use the archived decision. A later historical download delays label availability."""
    quotes, identities = {}, {}
    for run in runs:
        if run["mode"] != mode:
            continue
        as_of = parse_timestamp(run["as_of"])
        verified = parse_timestamp(run.get("verified_at", run["as_of"]))
        available = max(verified, parse_timestamp(run["captured_at"])) if (
            mode == "daily" and run.get("captured_at")) else verified
        if max(as_of, available) > now:
            continue
        day = run["trade_date"]
        _check(as_of.astimezone(CHINA).date() == _date(day) and verified >= as_of, "冻结批次日期或核验时点不符")
        for row in run["rows"]:
            key = row["entity_id"], day
            signal = row["signal_id"]
            stamp = parse_timestamp(row["source_time"])
            receipt = parse_timestamp(row["received_time"])
            _check(STOCK.fullmatch(key[0]) and stamp.astimezone(CHINA).date().isoformat() == day
                   and stamp.astimezone(CHINA).time() >= time(15) and stamp <= as_of and stamp <= receipt <= verified
                   and row["status"] in ("eligible", "blocked", "observe", "no_match"),
                   "留档证券、日线时点或信号状态不符")
            _check(identities.setdefault(signal, key) == key, "同一信号关联了不同证券或交易日")
            if key in quotes:
                old_run, old, prior_available = quotes[key]
                _check(old == row and old_run["as_of"] == run["as_of"] and old_run["version"] == run["version"]
                       and old_run.get("verified_at") == run.get("verified_at") and prior_available == available,
                       "同股同日冻结证据不一致")
                continue
            quotes[key] = run, row, available
    return quotes


def _pct(ratio):
    with localcontext(Context(prec=34)):
        return format(Decimal(ratio.numerator) * 100 / ratio.denominator, ".8f")


def _return(entry, exit_price, costs, slip):
    paid = entry * (1 + slip) * (1 + costs["buy_bps"])
    received = exit_price * (1 - slip) * (1 - costs["sell_bps"])
    return _pct(received / paid - 1)


def _prices(quote):
    close = Fraction(Decimal(quote["price"]))
    bar = quote.get("bar") or {}
    low = None if bar.get("low") is None else Fraction(Decimal(bar["low"]))
    _check(close > 0 and (low is None or 0 < low <= close)
           and (bar.get("close") is None or Decimal(bar["close"]) == close), "后验日线价格冲突")
    return close, low


def _limit(condition, quote):
    """Compare the declared close state with any independently frozen limits."""
    declared = condition["limit"]
    if not quote:
        return declared
    bar = quote[1].get("bar") or {}
    price = Decimal(quote[1]["price"])
    for key, direction in (("upper_limit", "up"), ("lower_limit", "down")):
        if bar.get(key) is not None:
            equal = price == Decimal(bar[key])
            if equal != (declared == direction):
                return "conflict"
    return declared


def _execution(result, quotes, conditions, costs):
    if result["status"] != "eligible":
        return "not_selected", "原判未入选，不模拟交易"
    if result.get("late_capture"):
        return "blocked", "原判留档时已过有效期或未赶上模拟买入"
    if result["entry_interrupted"]:
        return "blocked", "原信号在模拟买入前已遇风险或暂停复核"
    if result["delisted"]:
        return "blocked", "窗口内退市，不能假定退出价或清算收益"
    if result["horizon"] == 1:
        return "blocked", "次日收盘模拟买入，当日不可按 T+1 卖出"
    entity = result["entity_id"]
    missing = []
    for day, field, limit, label in ((result["entry_date"], "buyable", "up", "买入"),
                                     (result["exit_date"], "sellable", "down", "卖出")):
        if not day:
            continue
        condition = conditions.get((entity, day))
        if condition is None:
            missing.append(label)
            continue
        # A code alone cannot bind a limit or quote to this security.
        price = result["entry_price" if field == "buyable" else "exit_price"]
        state = _limit(condition, quotes.get((entity, day)) if price is not None else None)
        if condition["trade_status"] != "traded":
            return "blocked", f"{label}日未正常交易"
        if state == limit or condition[field] is False:
            return "blocked", f"{label}受涨跌停或不可成交条件限制"
        if state in (None, "conflict") or condition[field] is not True:
            missing.append(label)
    if result["state"] != "mature":
        return result["state"], ""
    if missing:
        return "unknown", "、".join(missing) + "成交或涨跌停证据不足或冲突"
    if not (_COSTS - {"stress_bps"}) <= costs.keys():
        return "unknown", "双边费用或滑点未明确"
    entry, exit_price = (Fraction(Decimal(result[k])) for k in ("entry_price", "exit_price"))
    if result["adjusted"]:
        entry *= Fraction(quotes[entity, result["entry_date"]][1]["adjustment"]["factor"])
        exit_price *= Fraction(quotes[entity, result["exit_date"]][1]["adjustment"]["factor"])
    slip = costs["slippage_bps"]
    result["net_pct"] = _return(entry, exit_price, costs, slip)
    if "stress_bps" not in costs:
        return "simulated", "未提供额外压力滑点"
    result["stress_pct"] = _return(entry, exit_price, costs, slip + costs["stress_bps"])
    return "simulated", ""


def _window_risk(row, start, until, known):
    """Replay each earlier chain to the decision, then retain the first interruption."""
    active, first = {}, None
    for change in row.get("interruptions", []):
        when = parse_timestamp(change["known_at"])
        if when > until:
            continue
        known = max(known, when, parse_timestamp(change["recorded_at"]))
        hold = change["hold"]
        if when <= start:
            active[change["chain"]] = hold
        elif hold and (not first or when < first[0] or when == first[0] and hold == "block"):
            # A later release cannot retroactively restore an interrupted opportunity.
            first = when, hold
    for hold in ("block", "review"):
        if hold in active.values():
            return (start, hold), known
    return first, known


def _label(origin, horizon, calendar, quotes, conditions, costs):
    run, row, available = origin
    entity, start = row["entity_id"], run["trade_date"]
    calendar_time, cutoff, trading_days, segments = calendar
    first = bisect_right(trading_days, start)
    # Keep failures already observed before an evidence gap. Do not count
    # a later quote as the missing trading day or skip a delisted security.
    valid_start = first > 0 and trading_days[first - 1] == start
    dates = [day for day in trading_days[first:first + horizon]
             if valid_start and segments[day] == segments[start]]
    enough = len(dates) == horizon
    contiguous = valid_start and (enough or segments[start] == segments.get(cutoff))
    result = {k: row[k] for k in ("entity_id", "signal_id", "snapshot_id", "price", "status")}
    result["name"] = row.get("name")
    same_security = _text(result["name"])
    result.update({k: run[k] for k in ("mode", "trade_date", "version", "as_of")})
    result.update(horizon=horizon, state="unknown", entry_date=dates[0] if dates else None,
                  exit_date=dates[-1] if dates and enough else None, entry_price=None, exit_price=None,
                  observed_pct=None, gross_pct=None, mae_pct=None, close_mae_pct=None,
                  invalidated=None, invalidation_date=None, invalidation_reason=None, delisted=False,
                  net_pct=None, stress_pct=None, adjusted=False, entry_interrupted=False)
    known = max(available, calendar_time)
    if dates:
        until = datetime.combine(_date(dates[-1]), time(15), CHINA)
        entry_cutoff = datetime.combine(_date(dates[0]), time(15), CHINA)
        if run["mode"] == "daily" and (available >= entry_cutoff or
                run.get("expires_at") and available >= parse_timestamp(run["expires_at"])):
            result.update(late_capture=True, entry_interrupted=True)
    if row.get("risk_stop"):
        # A frozen opportunity can have a perfectly observable later price
        # without ever having been available for a simulated entry.
        result.update(entry_interrupted=True, invalidation_date=start,
                      invalidation_reason="收盘时仍有未解除的盘中硬风险")
    original, _ = _prices(row)
    previous = original
    prices, lows, issues = [], [], []
    coherent = risk_covered = True
    if not contiguous:
        issues.append("交易日历存在缺口，无法确定持有窗口")
    elif not enough:
        result["state"] = "pending"
        issues.append("尚未经过所需开市日")
    chain = [(run, row)]
    has_action = False
    for day in dates:
        key = entity, day
        condition, quote = conditions.get(key), quotes.get(key)
        if condition:
            known = max(known, parse_timestamp(condition["known_at"]))
            status = condition["trade_status"]
            if status != "traded":
                result["delisted"] |= status == "delisted"
                if not result["invalidation_date"]:
                    result.update(invalidation_date=day, invalidation_reason="退市" if status == "delisted" else "停牌")
                issues.append("退市，缺少清算证据" if status == "delisted" else "停牌，无当日成交价")
                if quote:
                    issues.append("交易状态与冻结行情冲突")
                coherent = False
            has_action |= condition["corporate_action"] is True
        if not condition or condition["corporate_action"] is None:
            issues.append("缺少当日除权或交易状态核验")
        if not quote:
            issues.append("缺少同股已核实日线")
            coherent = risk_covered = False
            continue
        subsequent, later, observed = quote
        known = max(known, observed)
        # Reusing the original name later cannot prove continuity over a gap.
        if not same_security or later.get("name") != result["name"]:
            same_security = coherent = risk_covered = False
            result["state"] = "unknown"
            issues.append("证券名称缺失或变化，身份延续待核")
            continue
        price, low = _prices(later)
        action = condition and condition["corporate_action"] is True
        adjustment = later.get("adjustment")
        previous_run, previous_row = chain[-1]
        chain.append((subsequent, later))
        if adjustment:
            if (adjustment["action"] != "none") != bool(action):
                coherent = False
                issues.append("权益事件与冻结复权依据冲突")
            # With no action the raw prices suffice. Explicit evidence to
            # the contrary still invalidates a same-series comparison.
            old = previous_row.get("adjustment")
            if adjustment["previous_trade_date"] != previous_run["trade_date"] or (
                    not action and old and old["series"] == adjustment["series"] and _chain(chain[-2:])):
                coherent = False
                issues.append("复权原件的相邻交易日或同序列因子冲突")
        if not action and Fraction(Decimal(later["prior"])) != previous:
            coherent = False
            issues.append("参考前收未衔接，不拼接跨口径价格")
        previous = price
        prices.append(price)
        if low is not None:
            lows.append(low)
        if day == result["entry_date"]:
            result["entry_price"] = later["price"]
        if day == result["exit_date"]:
            result["exit_price"] = later["price"]
        stop = later.get("risk_stop")
        if stop:
            _check(stop["entity_id"] == entity and stop["trade_date"] == day, "盘中否决与后验证券或日期不符")
            seen = max(parse_timestamp(stop[k]) for k in ("source_time", "known_at", "checked_at"))
            known = max(known, seen)
            if seen <= until:
                result["entry_interrupted"] |= seen <= entry_cutoff
                if not result["invalidation_date"]:
                    result.update(invalidation_date=day, invalidation_reason="后续盘中硬风险未解除")
        if later["status"] == "blocked" and not result["invalidation_date"]:
            result.update(invalidation_date=day, invalidation_reason="后续冻结判定出现硬风险拦截")
        if later["status"] == "observe":
            risk_covered = False
    if has_action:
        if len(chain) != len(dates)+1 or _chain(chain):
            issues.append("除权除息缺少完整且已核准的调整链")
            coherent = False
        elif coherent:
            original *= Fraction(row["adjustment"]["factor"])
            ratios = [Fraction(r["adjustment"]["factor"]) for _, r in chain[1:]]
            prices = [p * f for p, f in zip(prices, ratios)]
            if len(lows) == len(dates):
                lows = [p * f for p, f in zip(lows, ratios)]
            result["adjusted"] = True
    if dates:
        start_time = parse_timestamp(run["as_of"])
        interruption, known = _window_risk(row, start_time, until, known)
        if interruption:
            when, hold = interruption
            result["entry_interrupted"] |= when <= entry_cutoff
            day = when.astimezone(CHINA).date().isoformat()
            if not result["invalidation_date"] or day < result["invalidation_date"]:
                if when == start_time:
                    reason = "原判时官方风险尚未解除" if hold == "block" else "原判时情报仍待复核"
                else:
                    reason = "后续官方公告触发硬风险" if hold == "block" else "后续情报暂停原信号"
                result.update(invalidation_date=day, invalidation_reason=reason)
    if result["invalidation_date"]:
        result["invalidated"] = True
    if coherent and enough and dates:
        result["observed_pct"] = _pct(prices[-1] / original - 1)
        if not issues:
            result["state"] = "mature"
            result["gross_pct"] = result["observed_pct"]
            result["close_mae_pct"] = _pct(min(original, *prices) / original - 1)
            if len(lows) == horizon:
                result["mae_pct"] = _pct(min(original, *lows) / original - 1)
            else:
                issues.append("缺少盘中最低价，仅可核对收盘口径不利变化")
            if result["invalidated"] is None and risk_covered:
                result["invalidated"] = False
    execution, reason = _execution(result, quotes, conditions, costs)
    result.update(execution=execution, known_at=known.isoformat())
    result["reason"] = "；".join(dict.fromkeys(issues + ([reason] if reason else [])))
    return result


def evaluate_outcomes(runs, spec, now):
    """Evaluate every frozen decision in the cohort, without mutating the source."""
    mode = spec["mode"]
    start, end = _date(spec["start_date"]), _date(spec["end_date"])
    horizons = spec["horizons"]
    _check(now.utcoffset() is not None and mode in ("daily", "historical", "synthetic")
           and start <= end and isinstance(horizons, list) and horizons
           and all(type(n) is int and n > 0 for n in horizons) and len(set(horizons)) == len(horizons),
           "研究用途、范围或交易日窗口无效")
    calendar = _calendar(spec["calendar"], now)
    conditions = _conditions(spec.get("conditions", []), set(calendar[2]), now)
    costs = _fees(spec.get("costs", {}))
    quotes = _index(runs, mode, now)
    _check(not calendar_conflict(spec, (day for _, day in quotes)), "研究日历休市日与冻结交易日冲突")
    entries = [quotes[key] for key in sorted(quotes, key=lambda x: (x[1], x[0]))
               if start <= _date(key[1]) <= end]
    rows = [_label(entry, n, calendar, quotes, conditions, costs)
            for entry in entries for n in sorted(horizons)]
    counts = dict(total=len(rows), eligible=sum(r["status"] == "eligible" for r in rows),
                  delisted=sum(r["delisted"] for r in rows), invalidated=sum(r["invalidated"] is True for r in rows))
    for field, states in (("state", ("mature", "pending", "unknown")),
                          ("execution", ("simulated", "blocked", "not_selected"))):
        for state in states:
            counts[state] = sum(r[field] == state for r in rows)
    for state in ("unknown", "pending"):
        counts["execution_" + state] = sum(r["execution"] == state for r in rows)
    return {"rows": rows, "counts": counts, "signal_count": len(entries), "trading_days": calendar[2]}
