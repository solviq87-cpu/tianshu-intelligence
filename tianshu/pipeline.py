"""One daily run, from a frozen data export to auditable decisions."""

from collections import Counter
from datetime import datetime, time
from decimal import Context, Decimal, localcontext
from fractions import Fraction

from contracts.daily_eligibility import DailyFacts, RiskReview, SnapshotKey, assess_daily, valid_score
from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import CHINA, _in_units, daily_measures, normalized_id, verified_close
from .facts import (CLOSING_AMOUNTS, _LOW_COVERAGE, _announcements, _risk, _bound_payload, _canonical, _check, _fingerprint,
                    _decision_sources, _scheduled_closure, _simulated_source, _text, snapshotter, traded_scope)
from .strategy import _MARKET_FIELDS, _assess, market_regime, observed_breadth
from .market import check_exact_amount, context_evidence, daily_bar
from .charts import validate_minutes
from .chart_evidence import validate_chart_evidence
from .rotation import ROTATION_FIELDS, rotation_evidence

VERSION = "1.0.0"
_POOL_PACKETS = ("frontier", "shortline", "preseal", "catchup", "system_picks", "reserve", "auction",
                 "momentum", "wash_pool", "relay")


def _proof(data, day, batch, cutoff):
    _check(isinstance(data, dict) and data.get("trade_date") == day
           and data.get("batch_id") == batch, "证据日期或批次与日线不一致")
    _check(_text(data.get("source")), "缺少证据来源")
    known = parse_timestamp(data.get("known_at"))
    _check(known <= cutoff and known.astimezone(CHINA).date().isoformat() == day,
           "证据时间不在当日可知范围内")
    return known


def _check_session(data, ref, permit, day, cutoff):
    """All external evidence must have been knowable at the original decision."""
    calendar, master = permit.get("calendar"), permit.get("master")
    for record, source in ((calendar, data["calendar_source"]), (master, data["master_source"])):
        _check(isinstance(record, dict) and record.get("source") == source
               and record.get("trade_date") == day
               and parse_timestamp(record.get("known_at")) <= cutoff,
               "日历或名册来源、日期、可知时刻不符")
    shared = {"source", "trade_date", "known_at"}
    benchmark = ref["benchmark"]
    known = parse_timestamp(benchmark["known_at"])
    _check(known <= cutoff and ("decision_at" in data or parse_timestamp(benchmark["received_time"]) <= known),
           "核价证据晚于原判定或当日尚未接收")
    _check(calendar.keys() == shared | {"is_open", "session_close"}
           and master.keys() == shared | {"securities"}, "日历或名册含未核验字段")
    _check(calendar.get("is_open") is True
           and parse_timestamp(calendar.get("session_close")) == parse_timestamp(ref["session_close"]),
           "独立日历不支持该交易日或收盘时刻")
    securities = traded_scope(master)
    _check(securities.keys() == ref["closes"].keys(),
           "当日证券名册没有覆盖同一核对范围")
    for record in data["evidence"]:
        stock = securities[record["entity_id"]]
        _check(isinstance(stock, dict)
               and stock.keys() == {"name", "sector", "trade_status", "is_st", "tradable"}
               and stock.get("trade_status") == "traded"
               and stock.get("name") == record.get("name") and stock.get("sector") == record.get("sector")
               and all(type(stock.get(k)) is bool and stock[k] is record.get(k)
                       for k in ("tradable", "is_st")), "证券身份、板块或交易状态与独立名册不符")


def _packet_sources(packet):
    validate_observation(packet)
    _check(packet["quality"] == "available", "补充行情不可用")
    return packet["source"], packet["payload"]["upstream"]


def _evidence_sources(data):
    """Check the sources actually used, including embedded upstreams, before freezing a daily receipt."""
    sources = {data["calendar_source"], data["master_source"]}
    for field in ("breadth", "context", "next_session", "rotation", *_POOL_PACKETS):
        if field in data["market"]:
            sources.update(_packet_sources(data["market"][field]))
    for stock in data["evidence"]:
        for field in ("bar", "minutes", "pattern_inputs", "relay_review", "book", "adjustment", "wash"):
            if field in stock:
                sources.update(_packet_sources(stock[field]))
        _check(isinstance(stock.get("research", []), list), "研究证据必须按分项提供")
        for packet in stock.get("research", []):
            sources.update(_packet_sources(packet))
        extra = stock.get("measurements", {})
        _check(isinstance(extra, dict) and extra.keys() <= CLOSING_AMOUNTS | {"turnover_pct", "volume_ratio"},
               "补充行情只接受换手率、量比、主力净额及两种市值")
        for packet in extra.values():
            sources.update(_packet_sources(packet))
    for record in [data["market"], *data["evidence"]]:
        sources.add(record.get("source"))
        announcements = record.get("announcements")
        if isinstance(announcements, dict):
            if announcements.get("items"):
                _check(_text(announcements.get("source")), "含公告明细时必须提供获准来源")
            if announcements.get("source"):
                sources.add(announcements["source"])
    _check(all(map(_text, sources)), "缺少数据、日历或证券名册来源")
    if data["mode"] == "daily":
        _decision_sources(sources)
    return sources


def _authorize(data, reference, permit, day, now, cutoff):
    mode = data["mode"]
    _check(mode in ("synthetic", "historical", "daily"), "输入用途无效")
    sources = _evidence_sources(data)
    sources.add(reference["source"])
    _check(_text(reference["source"]), "缺少报价来源")
    if mode == "synthetic":
        _check(reference["source"] == "synthetic", "合成输入须使用合成来源")
        return
    sources.update((reference["quote_origin"]["upstream"], reference["benchmark"]["source"],
                    reference["benchmark"]["upstream"]))
    for proof in (reference["quote_origin"], reference["benchmark"]):
        for origin in proof.get("origins", {}).values():
            sources.update((origin["source"], origin["upstream"]))
    _check(not any(map(_simulated_source, sources)), "禁止将合成或模拟输入改标为真实或历史数据")
    # The operator must verify the underlying agreement outside the program.
    _check(isinstance(permit, dict) and normalized_id(permit.get("evidence_ref"))
           and permit.get("mode") == mode and permit.get("trade_date") == day
           and permit.get("batch_id") == reference["batch_id"]
           and isinstance(permit.get("sources"), list) and sources <= set(permit["sources"])
           and permit.get("local_analysis_and_archive") is True
           and parse_timestamp(permit.get("valid_until")) > now,
           "未提供匹配本批次、用途和全部来源的有效本地分析与留档授权记录")
    _check(set(permit) == {"mode", "trade_date", "batch_id", "sources", "evidence_ref",
                           "local_analysis_and_archive", "valid_until", "calendar", "master"},
           "本地核对材料缺失或含未核验字段")
    _check_session(data, reference, permit, day, cutoff)


def _market_breadth(market, scores, quotes, close, verified, known, replay, *, excluded, evidence):
    packet = market["breadth"]
    fields = ("universe_size", "qualified_observed", "qualified_up", "qualified_down", "qualified_flat")
    payload = _bound_payload(packet, market, "CN:market:A", fields, close, verified, known, replay)
    counts = {key: payload[key] for key in fields}
    score = observed_breadth(**counts)
    missing = counts["universe_size"] - counts["qualified_observed"]
    reserved = len(excluded)
    # Overlap can disprove a claimed partition, never supply its denominator.
    directions = {"qualified_up": 0, "qualified_down": 0, "qualified_flat": 0}
    for entity, (observation, _) in quotes.items():
        quote = observation["payload"]
        price, prior = quote["close_cny_unadjusted"], quote["reference_close_cny"]
        # The original breadth partition admits returns in [-100%, +100%].
        # Both prices are positive. Keep any larger move as a quote only.
        if evidence[entity].get("tradable") is False or Fraction(price) > 2 * Fraction(prior):
            reserved += 1
            continue
        key = "qualified_up" if price > prior else "qualified_down" if price < prior else "qualified_flat"
        directions[key] += 1
    _check(counts["universe_size"] >= len(quotes) + len(excluded) and missing >= reserved,
           "独立市场分母或合格覆盖与已证未交易、不可交易或涨幅超出统计范围的证券冲突")
    # Confirmed exclusions are already outside the qualified partition.
    # They cannot absorb a contradictory traded return as well.
    unobserved = missing - reserved
    _check(sum(max(0, n - counts[k]) for k, n in directions.items()) <= unobserved,
           "市场覆盖与本批收盘涨跌方向冲突")
    if score is not None and "breadthScore" in scores:
        direct = scores["breadthScore"]
        _check(valid_score(direct) and score == direct, "市场宽度分与合格覆盖复算结果冲突")
    evidence = dict(counts, source=packet["source"], source_time=packet["source_time"],
                    received_time=packet["received_time"], known_at=payload["known_at"],
                    score=str(score) if score is not None else None)
    # A direct score cannot override an explicitly insufficient denominator.
    return scores | {"breadthScore": score}, evidence


def _bar(ev, price, amount, native, close, verified, known, replay):
    packet = ev["bar"]
    fields = {"open", "high", "low", "close", "volume", "currency", "price_basis", "volume_unit"}
    options = {"no_price_limit", "upper_limit", "lower_limit", "float_cap_cny", "total_cap_cny", "limit_pct"}
    fields.update(options.intersection(packet["payload"]))
    payload = _bound_payload(packet, ev, ev["entity_id"], fields, close, verified, known, replay)
    return daily_bar(payload, price, amount, native) | {
        k: packet[k] for k in ("source", "source_time", "received_time")}


def _measurements(ev, turnover, close, verified, known, replay):
    """Bind each supplemental reading before it can enter the existing rules."""
    values = {"turnover_pct": turnover, "volume_ratio": ev.get("volume_ratio")}
    evidence = {}
    for field, packet in ev.get("measurements", {}).items():
        cash = field in CLOSING_AMOUNTS
        fields = (field, "value_basis", "trading_scope") if cash else (field,)
        payload = _bound_payload(packet, ev, ev["entity_id"], fields, close, verified, known, replay)
        value = payload[field]
        _check(type(value) in (int, Decimal), "补充行情数值格式有误")
        number = Decimal(value)
        if cash:
            _in_units(number.copy_abs(), 100)
            stamp = parse_timestamp(packet["source_time"]).astimezone(CHINA)
            _check(payload["value_basis"] == "exact" and payload["trading_scope"] == "full_day"
                   and stamp.date().isoformat() == ev["trade_date"]
                   and (ev["trade_date"] < "2026-07-06" or stamp.time() >= time(15, 30))
                   and (field == "main_inflow_cny" or number > 0),
                   "主力净额或市值缺全日准确金额、有效市值或最终发布时间")
        else:
            # A zero can be a provider's no-data sentinel on a traded day.
            _check(number.is_finite() and number > 0
                   and abs(number.as_tuple().exponent) <= 256 and number.adjusted() <= 256,
                   "补充行情须为口径明确的正数，零占位不可补缺")
            previous = values[field]
            _check(previous is None or (type(previous) in (int, Decimal) and previous == value),
                   "补充行情与原始换手率或量比冲突")
            values[field] = value
        evidence[field] = {"source": packet["source"], "source_time": packet["source_time"],
                           "received_time": packet["received_time"], "value": str(value)}
    return values["turnover_pct"], values["volume_ratio"], evidence


def _check_market_totals(ev, native, bar, amount, turnover, independent):
    """Compare like-for-like fields. Benchmark values never fill missing factors."""
    total, reported = daily_measures({"name": ev["name"]}, independent)
    if amount is not None:
        _check(type(amount) in (int, Decimal) and amount == total
               and (native or ev.get("amount_unit") == "CNY"), "独立原表与日线成交总额不一致")
    parts = native or ev.get("amount_parts", {})
    for field in ("auction_cny", "after_hours_cny"):
        if parts.get(field) is not None:
            _check(parts[field] == independent[field], "独立原表与竞价或盘后成交额不一致")
    if reported is not None and turnover is not None:
        _check(type(turnover) in (int, Decimal) and abs(Fraction(turnover)-Fraction(reported)) <= Fraction(1, 200),
               "原表披露换手率与日线不一致")
    prices = independent["bar"]
    if bar.get("no_price_limit") and any(k in prices for k in ("upper_limit", "lower_limit")):
        raise ValueError("无限价与独立限价证据冲突")
    for k in ("open", "close", "high", "low", "upper_limit", "lower_limit"):
        if k in prices and k in bar:
            _check(Decimal(prices[k]) == Decimal(bar[k]), "独立原表与日线四价或限价不一致")
    if bar.get("volume") is not None:
        if prices["volume"] is not None:
            _check(Decimal(prices["volume"]) == Decimal(bar["volume"]), "独立原表与日线成交股数不一致")
        else:
            # The SZSE display gives a whole-lot bound, never exact shares.
            after = Fraction(independent["after_hours_cny"]) / Fraction(Decimal(prices["close"]))
            maximum = independent["auction_volume_upper_shares"] + after
            _check(maximum - 198 <= Decimal(bar["volume"]) <= maximum, "深市原表整手区间与日线股数冲突")


def _auction_limit(venue, bar, ev, price):
    """An exact split can tighten a ceiling, never create a reported volume."""
    parts = venue or ev.get("amount_parts", {})
    limit = venue.get("auction_volume_upper_shares")
    if parts.get("after_hours_cny") is not None and parts.get("auction_cny") is not None:
        after = Fraction(parts["after_hours_cny"]) / Fraction(price)
        _check(after.denominator == 1 and parts["auction_cny"] > 0, "盘后固定价格金额或竞价金额冲突")
        if bar.get("volume") is not None:
            auction = int(bar["volume"]) - after.numerator
            check_exact_amount((bar[k] for k in ("open", "high", "low", "close")), auction, parts["auction_cny"])
            limit = min(limit, auction) if limit is not None else auction
    return limit


def _run(data, ref, now, permit, history):
    _check(now.utcoffset() is not None, "当前时刻缺少时区")
    _check(data.keys() <= {"observations", "mode", "decision_at", "expires_at", "calendar_source",
                           "master_source", "evidence", "market"}, "快照含未核验字段")
    quotes, checks = verified_close(ref, data["observations"], require_independent=data.get("mode") != "synthetic")
    verified = parse_timestamp(ref["as_of"])
    _check("decision_at" not in data or data["mode"] == "historical",
           "仅历史回放可另列原判定时刻")
    decision_at = data.get("decision_at", ref["as_of"])
    cutoff = parse_timestamp(decision_at)
    close_time = parse_timestamp(ref["session_close"])
    expires = parse_timestamp(data["expires_at"])
    session = close_time.astimezone(CHINA)
    day = session.date()
    _check(not _scheduled_closure(day), "周末或公告休市日，请核对交易日历")
    _check(session.time() == time(15), "仅支持沪深北普通交易日北京时间15点收盘的股票日线")
    batch = ref["batch_id"]
    _check(close_time <= cutoff <= verified <= now and cutoff < expires
           and cutoff.astimezone(CHINA).date() == day,
           "原判定须在交易日收盘后且处于有效窗口内，跨日核验须提供当时判定时刻")
    if data["mode"] == "daily":
        _check(day == now.astimezone(CHINA).date() and now < expires,
               "非当日日线或已过期，请按获准历史用途复核")
    records = data["evidence"]
    _check(isinstance(records, list) and all(isinstance(e, dict) for e in records)
           and isinstance(data["market"], dict), "缺少证券或市场证据")
    by_key = {e["entity_id"]: e for e in records}
    _check(len(records) == len(by_key) and by_key.keys() == ref["closes"].keys(),
           "证券证据重复、缺失或超出核对范围")
    _authorize(data, ref, permit, day.isoformat(), now, cutoff)
    master = permit["master"]["securities"] if data["mode"] != "synthetic" else {}
    excluded = [dict(entity_id=k, name=v["name"], reason="停牌" if v["trade_status"] == "suspended" else "全天无成交")
                for k, v in sorted(master.items()) if k not in by_key]
    market = data["market"]
    _check(market.keys() <= {"trade_date", "batch_id", "known_at", "source", "scores", "risk",
                             "breadth", "context", "next_session", "rotation", *_POOL_PACKETS},
           "市场证据含未核验字段")
    market_time = _proof(market, day.isoformat(), batch, cutoff)
    _check(market_time >= close_time, "未收盘的市场统计不能用于收盘判定")
    market_state, market_reason = _risk(market.get("risk"))
    market_scores = market.get("scores", {})
    _check(isinstance(market_scores, dict), "市场分项格式有误")
    breadth = None
    context = None
    next_session = None
    if any(key in market for key in _POOL_PACKETS):
        from .pool_archive import validate_market_packets
        validate_market_packets(market, close_time, verified, market_time, "decision_at" in data)
    if "next_session" in market:
        from .review import project_next_session
        packet = market["next_session"]
        _bound_payload(packet, market, "CN:market:A", ("calendar", "securities"),
                       close_time, verified, market_time, "decision_at" in data)
        next_session = project_next_session(packet, by_key)
    if "context" in market:
        packet = market["context"]
        payload = _bound_payload(packet, market, "CN:market:A", ("indexes", "membership_at", "sector_sizes"),
                                 close_time, verified, market_time, "decision_at" in data)
        context = context_evidence(payload, Counter(e["sector"] for e in records), close_time)
        context.update({k: packet[k] for k in ("source", "source_time", "received_time")})
        context["known_at"] = payload["known_at"]
    if "breadth" in market:
        market_scores, breadth = _market_breadth(
            market, market_scores, quotes, close_time, verified, market_time, "decision_at" in data,
            excluded=excluded, evidence=by_key)
        if breadth["score"] is None and market_state == "clear":
            market_state, market_reason = "unknown", _LOW_COVERAGE
    # Delivery order is not part of the identity of a batch.
    data = data | {field: sorted(data[field], key=lambda r: r["entity_id"])
                   for field in ("observations", "evidence")}
    rows = []
    snapshot = snapshotter(market)
    regime = market_regime(market_scores)
    regime["observed"] = {label: str(market_scores[field]) for field, label in _MARKET_FIELDS.items()
                          if label not in regime["missing"]}
    scope = dict(mode=data["mode"], trade_date=day.isoformat(), as_of=decision_at, verified_at=ref["as_of"])
    for original in data["observations"]:
        entity = original["entity_id"]
        obs, native = quotes[entity]
        ev = by_key[entity]
        _check(ev.keys() <= {"entity_id", "trade_date", "batch_id", "known_at", "source",
                             "name", "sector", "turnover_pct", "turnover_bp", "volume_ratio",
                             "amount", "amount_unit", "amount_parts", "measurements", "bar", "minutes",
                             "is_st", "tradable", "factors", "sector_risk", "announcements",
                             "pattern_inputs", "research", "relay_review", "book", "adjustment", "wash"},
               "个股证据含未核验字段")
        known = _proof(ev, day.isoformat(), batch, cutoff)
        received = parse_timestamp(obs["received_time"])
        # A later download of a historical quote cannot change the original
        # information set. Current decisions still require actual receipt.
        if "decision_at" in data:
            _check(known >= parse_timestamp(obs["source_time"]), "历史因子早于行情源时刻")
        else:
            _check(known >= received, "当日因子早于本次行情接收")
        _check(_text(ev.get("name")) and _text(ev.get("sector")), "缺少证券名称或板块")
        quote = obs["payload"]
        price, prior = quote["close_cny_unadjusted"], quote["reference_close_cny"]
        pct = (Fraction(price) - Fraction(prior)) * 100 / Fraction(prior)
        factors = ev.get("factors", {})
        _check(isinstance(factors, dict), "因子格式有误")
        amount, turnover = daily_measures(ev, native)
        turnover, ratio, measurements = _measurements(
            ev, turnover, close_time, verified, known, "decision_at" in data)
        chart = {}
        bar = native.get("bar", {})
        unit = "CNY" if native else ev.get("amount_unit")
        valid_amount = amount if unit == "CNY" and type(amount) in (int, Decimal) else None
        if "bar" in ev:
            bar = _bar(ev, price, valid_amount, bar, close_time, verified, known, "decision_at" in data)
            chart["bar"] = bar
        independent = checks.get(entity)
        if independent:
            _check_market_totals(ev, native, bar, amount, turnover, independent)
        venue = native or independent or {}
        auction_cap = _auction_limit(venue, bar, ev, price)
        # Each disclosed limit must bracket the day's applicable reference.
        for bounds in (bar, independent["bar"] if independent else {}):
            _check(("upper_limit" not in bounds or Decimal(bounds["upper_limit"]) >= prior)
                   and ("lower_limit" not in bounds or Decimal(bounds["lower_limit"]) <= prior),
                   "日线限价与当日适用前收冲突")
        chart.update(validate_chart_evidence(ev, close_time, verified, known, "decision_at" in data,
                                             prior=prior, bar=bar))
        if (any(k in ev for k in ("pattern_inputs", "research", "relay_review", "wash"))
                or CLOSING_AMOUNTS.intersection(measurements)):
            from .pool_archive import validate_inputs
            validate_inputs(ev, close_time, verified, known, "decision_at" in data,
                            bar=bar, amount=valid_amount)
        if "minutes" in ev:
            # A 15:00 minute cannot contain later fixed-price trades. Keep the
            # verified full-day figures intact for daily rules and archives.
            minute_amount = (venue or ev.get("amount_parts", {})).get("auction_cny", valid_amount)
            limits = bar
            if auction_cap is not None:
                cap = auction_cap
                if bar.get("volume") is not None:
                    cap = min(cap, Decimal(bar["volume"]))
                limits = venue.get("bar", {}) | bar | {"volume": cap}
            chart["minutes"] = validate_minutes(ev["minutes"], ev, verified, known, "decision_at" in data,
                                                price=price, amount=minute_amount, bar=limits or None)
        sector, sector_reason = _risk(ev.get("sector_risk"))
        announcements, ann_reason = _announcements(ev.get("announcements"), entity, known)
        derived = None
        if history and bar.get("volume"):
            stock = dict(entity_id=entity, name=ev["name"], prior=str(prior), price=str(price),
                         turnover=turnover, amount=valid_amount, snapshot_id=None, **chart)
            ratio, derived = history(scope, stock, bar, ratio)
            if derived and data["mode"] == "daily":
                expires = min(expires, parse_timestamp(derived["volume_ratio"]["valid_until"]))
        key = SnapshotKey(entity, day, batch, snapshot(original, ev, derived))
        facts = DailyFacts(key, obs["quality"], quote["trade_status"], ev.get("is_st"),
                           ev.get("tradable"), turnover, amount, unit, factors.get("riskScore"), name=ev["name"])
        review = RiskReview(key, market_state, sector, announcements)
        gaps, partial = [], []
        ensemble, rules = _assess(key, pct, turnover, factors, regime,
                                  amount_cny=amount if facts.amount_unit == "CNY" else None,
                                  volume_ratio=ratio, gaps=gaps, partial=partial)
        result = assess_daily(facts, review, ensemble)
        reasons = list(result.reasons)
        if ensemble is None:
            reasons = [r for r in reasons if r != "组合证据缺失或快照不符"]
            reasons.extend(gaps)
            reasons.append("无法判定组合" if gaps else "必要因子、换手率或市场分项不完整，无法判定组合")
        rows.append({
            "entity_id": entity, "name": ev["name"], "sector": ev["sector"],
            "signal_id": _fingerprint([data["mode"], entity, day.isoformat(), "close"]),
            "snapshot_id": key.snapshot_id, "source_time": obs["source_time"],
            **({"quote_source": obs["source"]} if "origins" in ref.get("quote_origin", {}) else {}),
            "received_time": obs["received_time"], "status": result.status,
            **chart,
            **({"derived": derived} if derived is not None else {}),
            **({"measurements": measurements} if measurements else {}),
            **({"partial_rules": partial} if partial else {}),
            "reasons": reasons, "rules": rules, "price": str(price), "prior": str(prior),
            "pct": f"{Decimal(pct.numerator) / pct.denominator:+.2f}",
            "amount": str(facts.amount) if facts.amount_unit == "CNY"
            and type(facts.amount) in (int, Decimal) and facts.amount >= 0 else None,
            "turnover": str(turnover) if type(turnover) in (int, Decimal) and turnover >= 0 else None,
            "risk": [["市场", market_state, market_reason], ["板块", sector, sector_reason],
                     ["公告", announcements, ann_reason]],
        })
    run = {
        "trade_date": day.isoformat(), "batch_id": batch, "source": ref["source"],
        "mode": data["mode"], "as_of": decision_at, "expires_at": data["expires_at"],
        "regime": regime,
        **({"breadth": breadth} if breadth else {}),
        **({"excluded": excluded} if excluded else {}),
        **({"context": context} if context else {}),
        **({"next_session": next_session} if next_session else {}),
        **({"verified_at": ref["as_of"]} if "decision_at" in data else {}),
        **({"benchmark_source": ref["benchmark"]["source"],
            "benchmark_time": ref["benchmark"]["source_time"]} if data["mode"] != "synthetic" else {}),
        "version": VERSION, "rows": rows,
        # Retain the actual point-in-time evidence locally, never return it over HTTP.
        "frozen_inputs": _canonical([ref, data]),
        "authorization_ref": permit["evidence_ref"] if data["mode"] != "synthetic" else None,
        "session_evidence": _canonical([permit["calendar"], permit["master"]])
        if data["mode"] != "synthetic" else None,
    }
    if data["mode"] == "daily":
        # Preserve the original decision window in frozen_inputs. Every live
        # consumer shares the shorter business / permission deadline.
        run["authorization_until"] = permit["valid_until"]
        if parse_timestamp(permit["valid_until"]) < expires:
            run["expires_at"] = permit["valid_until"]
        elif expires < parse_timestamp(data["expires_at"]):
            run["expires_at"] = expires.isoformat()
    if "rotation" in market:
        packet = market["rotation"]
        payload = _bound_payload(packet, market, "CN:market:A", ROTATION_FIELDS, close_time,
                                 verified, market_time, "decision_at" in data)
        run["rotation_evidence"] = rotation_evidence(payload, run) | {
            k: packet[k] for k in ("source", "source_time", "received_time")}
    return run


def analyze(data: dict, reference: dict, now: datetime, permit=None, *, db=None) -> dict:
    """Reject an invalid batch before opening the archive transaction."""
    try:
        from .pool_archive import decision_history
        with localcontext(Context(prec=34)), decision_history(db, now) as history:
            return _run(data, reference, now, permit, history)
    except (KeyError, TypeError, ArithmeticError, AttributeError, RecursionError) as exc:
        raise ValueError("输入字段、单位或数值格式不正确，整批未写入") from exc
