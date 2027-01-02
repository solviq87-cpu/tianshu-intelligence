"""Freeze the close review. Later observed openings are a separate read-time comparison."""

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
import json

from contracts.daily_eligibility import valid_score
from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .facts import _CLOSURES, _previous, _scheduled_closure
from .evidence import _sector_history, project_evidence
from .journal import _checked_runs, _transaction, _utc, daily_deadline
from .market import limit_result, opening_result, overview
from .movement import focus_reasons
from .outcomes import closing_path
from .rotation import rotation
from .events import event_holds


def project_next_session(packet, by_key):
    """Consume a market v0 packet after pipeline source, batch and time checks."""

    payload = packet["payload"]
    calendar, securities = payload["calendar"], payload["securities"]
    if not isinstance(calendar, list) or not calendar or not isinstance(securities, dict):
        raise ValueError("次日计划须有完整日历和明确证券范围")
    day = date.fromisoformat(payload["trade_date"])
    # A date increment only checks for gaps. Never infer opening from a weekday.
    for index, item in enumerate(calendar):
        day += timedelta(days=1)
        if (not isinstance(item, dict) or item.keys() != {"trade_date", "is_open"}
                or item["trade_date"] != day.isoformat()
                or item["is_open"] is not (index == len(calendar) - 1)
                or item["is_open"] and _scheduled_closure(day)
                or not item["is_open"] and day.year in _CLOSURES and not _scheduled_closure(day)):
            raise ValueError("次日日历未逐日覆盖至首个开市日或与已知开休市安排冲突")
    result = {}
    for entity, stock in securities.items():
        if (entity not in by_key or not isinstance(stock, dict)
                or stock.keys() != {"trade_date", "name", "is_st", "tradable"}
                or stock["trade_date"] != day.isoformat() or stock["name"] != by_key[entity]["name"]
                or type(stock["tradable"]) is not bool or type(stock["is_st"]) is not bool):
            raise ValueError("次日证券身份、适用交易日或交易资格不符")
        result[entity] = dict(tradable=stock["tradable"], is_st=stock["is_st"])
    return dict(trade_date=day.isoformat(), securities=result, known_at=payload["known_at"],
                source=packet["source"], source_time=packet["source_time"], received_time=packet["received_time"])


def _session_rows(run, session):
    if session is None:
        return {}
    if (any(run[k] != session[k] for k in ("mode", "trade_date", "batch_id"))
            or parse_timestamp(session["as_of"]) > parse_timestamp(run["as_of"])
            or parse_timestamp(session["as_of"]).astimezone(CHINA).date().isoformat() != run["trade_date"]):
        raise ValueError("复盘不能混用异批或事后盘中证据")
    rows = {row["entity_id"]: row for row in session["rows"]}
    if len(rows) != len(session["rows"]):
        raise ValueError("复盘证券重复")
    return rows


def _intraday(row, reading, cutoff):
    """Only confirmed opening matches and closing boards enter their own counts."""
    facts = dict(indicative=None, matched=None, streak=None, session_status=None)
    if not reading:
        return facts
    if (row["name"] != reading["name"] or row["sector"] != reading["sector"]
            or Decimal(row["prior"]) != Decimal(reading["prior"])):
        return dict(facts, session_status="冲突")
    if reading.get("intraday_signals"):
        facts["intraday_signals"] = [dict(item) for item in reading["intraday_signals"]]
    facts["session_status"] = reading["status"]
    if reading.get("risk_stop"):
        facts["risk_stop"] = reading["risk_stop"]
    if reading.get("screens"):
        facts["screens"] = [dict(item) for item in reading["screens"]]
    bar = row.get("bar", {})
    for kind in ("indicative", "matched"):
        point = reading["auction"].get(kind)
        if not point:
            continue
        if parse_timestamp(point["received_time"]) > cutoff:
            raise ValueError("竞价回包晚于盘中快照")
        if kind == "matched" and "open" in bar and Decimal(point["price"]) != Decimal(bar["open"]):
            facts["session_status"] = "冲突"
            continue
        facts[kind] = point["price"]
        facts[kind + "_at"] = point["source_time"]
        facts[kind + "_source"] = point["source"]
        if kind == "matched":
            facts["opening"] = opening_result(point["price"], row["prior"])
    relay = reading["relay"]
    if reading.get("kind") == "close" and reading.get("price") is not None:
        if parse_timestamp(reading["received_time"]) > cutoff:
            raise ValueError("封板回包晚于盘中快照")
        close = Decimal(row["price"])
        if (Decimal(reading["price"]) != close or relay.get("confirmed_close")
                and "upper_limit" in bar and Decimal(bar["upper_limit"]) != close):
            facts["session_status"] = "冲突"
        elif relay.get("touched") and facts["session_status"] not in ("冲突", "成交额待核"):
            if (bar.get("no_price_limit") or bar.get("upper_limit") and limit_result(bar) == "未触板"
                    or relay.get("sealed") is True and limit_result(bar) == "触板未封"
                    or relay.get("sealed") is False and limit_result(bar) == "收盘涨停"):
                facts["session_status"] = "冲突"
            else:
                required = ("first_at", "last_at", "breaks", "sealed", "seal_shares")
                if all(k in relay for k in required):
                    facts["board"] = {k: relay[k] for k in required}
                if relay.get("confirmed_close") is True and relay.get("sealed") is True:
                    facts.update(streak=relay["streak"], relay_at=reading["source_time"], relay_source=reading["source"])
    return facts


def _session_warning(facts):
    if facts.get("risk_stop"):
        return "盘中硬风险未解除，" + "、".join(facts["risk_stop"]["reasons"])
    if facts.get("session_status") == "成交额待核":
        return "缺少同口径封板成交额依据，须复核"
    if facts.get("session_status") in ("风险拦截", "暂停", "冲突"):
        return "盘中风险或证据冲突，须复核"
    if any(s["state"] == "收盘更正" for s in facts.get("intraday_signals", ())):
        return "首次量价与日线冲突，盘中信号已更正"


def _plan(row, facts, future, timely, hold):
    if row["status"] != "eligible":
        return False, "原信号未入选"
    if not timely:
        return False, "原判定已失效或缺冻结依据"
    if hold:
        return False, "原判时关联事件风险未解除" if hold == "block" else "原判时关联事件仍待核实"
    if facts.get("sector_warnings"):
        return False, "原判时板块联动风险待复核，暂不列入次日计划"
    if alert := _session_warning(facts):
        return False, alert
    if not future:
        return False, "缺下一交易日的已知日历"
    stock = future["securities"].get(row["entity_id"])
    if stock is None:
        return False, "缺次日证券资格证据"
    if not stock["tradable"] or stock["is_st"]:
        return False, "次日不可交易或存在风险警示"
    return True, "仅列入次日复核，届时须重核交易资格、行情和风险"


def _linkage(con, run, holds, instant):
    """Freeze what was knowable at close. A watch never overrides a decision."""
    target = dict(run, rows=[dict(row) for row in run["rows"]])
    project_evidence(target, sectors=True)
    for row in target["rows"]:
        if holds and row["signal_id"] in holds:
            row["event_hold"] = holds[row["signal_id"]]
    target["market_view"] = overview(target)
    prior = list(_sector_history(con, target, access_at=instant)) if con is not None else []
    comparison = rotation(target, prior)
    warnings = defaultdict(list)
    groups = []
    for sector in comparison["sectors"]:
        name = sector["name"]
        for member in sector["members"]:
            if sector["mainline_conflict"]:
                warnings[member].append(f"{name}主线证据冲突")
            elif sector["leadership"] == "fading":
                warnings[member].append(f"{name}退潮，跑输市场、封板减少且净流转负")
            if member in sector["conflicts"]:
                warnings[member].append(f"{name}梯队角色证据冲突")
        for role in sector["observed_roles"]:
            if role["role"] == "掉队":
                warnings[role["entity_id"]].append(f"{name}掉队，{role['basis']}")
        if sector["leadership"] or sector["observed_roles"] or sector["net_cny"] is not None:
            groups.append({k: sector[k] for k in (
                "kind", "name", "count", "size", "relative_pct", "breadth_pct", "leading_days",
                "net_cny", "flow_change_cny", "leadership", "leadership_basis", "mainline_conflict",
                "observed_roles", "conflicts")})
            groups[-1].update({k: sector.get(k) for k in (
                "sealed", "volume_change_pct", "amount_change_pct", "volume", "amount_cny",
                "effective_at", "mean_pct", "down_limit", "opened", "members")})
    link = dict(cohorts=comparison.get("cohort_research", []), market=comparison["market"], sectors=groups, focus=comparison["focus"],
                attribution=comparison["attribution"])
    if run["mode"] == "daily" and run.get("authorization_until"):
        link["focus_until"] = min(_utc(batch["authorization_until"]) for batch in [run, *prior])
    return target, link, warnings


def _closing_facts(row, facts, decision):
    """Separate daily facts from later observations of a previously frozen screen."""
    bar = row.get("bar", {})
    if facts["session_status"] in ("冲突", "成交额待核"):
        return
    if bar.get("no_price_limit") is True:
        facts["no_price_limit"] = True
    if bar.get("lower_limit") and bar.get("close"):
        facts["at_lower"] = Decimal(bar["close"]) == Decimal(bar["lower_limit"])
    if row.get("amount") is not None:
        facts["close_amount"] = str(row["amount"])
    upper = limit_result(bar)
    if upper:
        facts["limit_state"] = upper
        if upper == "收盘涨停" and all(bar.get(k) for k in ("open","low","high","close")):
            facts["one_price"] = Decimal(bar["low"]) == Decimal(bar["upper_limit"])
        if (facts.get("board") and facts["board"]["breaks"] and facts["board"]["sealed"] is False
                and upper == "触板未封"):
            facts["limit_state"] = "炸板"
        if upper == "收盘涨停" or Decimal(row["price"]) <= Decimal(row["prior"]):
            facts["unsealed_strong"] = False
        else:
            facts["unsealed_strong"] = next((p["hit"] for p in row.get("patterns", ())
                                             if p["name"] == "强势趋势形态"), None)
    if "open" in bar and "opening" not in facts:
        facts["opening"] = opening_result(bar["open"], row["prior"])
    if "opening" in facts:
        facts["opening"].update(price=facts.get("matched") or bar["open"], prior=row["prior"],
                                basis="开盘撮合" if facts.get("matched") else "收盘日线")
    if upper == "收盘涨停" or facts.get("unsealed_strong"):
        facts["comparison"] = {"eligible": "日线入选", "blocked": "硬风险排除",
                               "observe": "原证据待核", "no_match": "原规则未选，供漏选复核"}[row["status"]]
        if facts.get("risk_stop"):
            facts["comparison"] = "盘中硬风险拦截"
        elif row["status"] == "eligible" and row.get("event_hold"):
            # _linkage carries only what was known at the original decision.
            # Preserve the independent daily verdict and any non-selection reason.
            facts["comparison"] = "关联事件风险拦截" if row["event_hold"] == "block" else "关联事件待复核"
    for item in (*facts.get("screens", ()), *facts.get("intraday_signals", ())):
        if item.get("state") == "收盘更正" or "first_source_time" not in item:
            continue
        path = closing_path(row, item, decision, board=facts.get("board"))
        if path:
            item["after"] = path


def _frozen_focus(record):
    """A disputed closing print must never reserve a slot in tomorrow's watch."""
    approved = set(record.get("linkage", {}).get("focus", ()))
    return {row["entity_id"] for row in record["rows"] if row["entity_id"] in approved
            and not row.get("sector_warnings") and not _session_warning(row)}


def _snapshot(run, instant, session, holds=None, *, con=None):

    if not run.get("frozen_inputs"):
        return _empty(run, "证据不足", instant)
    day = date.fromisoformat(run["trade_date"])
    decision = parse_timestamp(run["as_of"])
    if not datetime.combine(day, time(15), CHINA) <= decision < datetime.combine(day + timedelta(days=1), time.min, CHINA):
        raise ValueError("复盘须使用当日收盘后的原判定")
    _, data = json.loads(run["frozen_inputs"], parse_float=Decimal)
    market = data["market"]
    by_key = {item["entity_id"]: item for item in data["evidence"]}
    if (run["mode"] != data["mode"] or run["trade_date"] != market["trade_date"]
            or run["batch_id"] != market["batch_id"] or parse_timestamp(market["known_at"]) > decision):
        raise ValueError("复盘与冻结市场证据不符")
    future = project_next_session(market["next_session"], by_key) if "next_session" in market else None
    if future != run.get("next_session") or future and parse_timestamp(future["known_at"]) > decision:
        raise ValueError("次日计划与冻结证据不符")
    timely = run["mode"] != "daily" or instant < _utc(daily_deadline(run["trade_date"], parse_timestamp(run["expires_at"])))
    readings = _session_rows(run, session)
    stops = {}
    if con is not None and run["mode"] == "daily":
        from .session_receipt import unresolved_stops
        stops = unresolved_stops(con, run, decision)
    projected, linkage, warnings = _linkage(con, run, holds, instant)
    cutoff = parse_timestamp(session["as_of"]) if session else None
    rows = []
    for row in projected["rows"]:
        entity = row["entity_id"]
        reading = readings.get(entity)
        facts = _intraday(row, reading, cutoff)
        if (reading and reading.get("events") and facts["session_status"] != "冲突"
                and (changes := focus_reasons(reading["events"], decision))):
            facts["focus_changes"] = changes
        if entity in stops and "risk_stop" not in facts:
            # A new batch or an expired tape cannot provide a clearance.
            # Preserve only the unresolved internal hold, not another feed's facts.
            facts["risk_stop"] = dict(stops[entity], reasons=["既有硬风险缺后续实报与更新依据"])
        _closing_facts(row, facts, decision)
        prior_board = linkage["market"].get("prior_chain", {}).get(entity)
        if prior_board is not None and "limit_state" in facts and linkage["market"].get("height") is not None:
            facts["prior_chain"] = prior_board
        if entity in warnings:
            facts["sector_warnings"] = warnings[entity]
        hold = holds.get(row["signal_id"]) if holds else None
        candidate, plan = _plan(row, facts, future, timely, hold)
        trend = run.get("trend_members", {}).get(entity)
        risk = row["risk"]
        if (trend and timely and trend["until"] > instant and not hold and not _session_warning(facts)
                and not facts.get("sector_warnings") and row["status"] in ("eligible", "observe")
                and {label for label, _, _ in risk} == {"市场", "板块", "公告"}
                and all(state == "clear" for _, state, _ in risk)):
            facts["trend_watch"] = trend
        rows.append(dict(entity_id=entity, signal_id=row["signal_id"], name=row["name"], sector=row["sector"],
                         price=row["price"], status=row["status"], reasons=row["reasons"], risk=row["risk"],
                         hits=[rule["name"] for rule in row["rules"] if rule["hit"] is True],
                         research=[("战法 · " if rule["group"] == "研究战法" else "") + rule["name"]
                                   for rule in row.get("patterns", []) if rule["hit"] is True],
                         research_pending=[dict(name=rule["name"], group=rule["group"], reasons=list(rule["reasons"]),
                                                **{k: rule[k] for k in ("risk_blocked", "observed_hit") if k in rule})
                                           for rule in row.get("patterns", []) if rule["hit"] is None],
                         candidate=candidate, plan=plan, **facts))
    linkage["focus"] = sorted(_frozen_focus(dict(linkage=linkage, rows=rows)))
    sentiment = market.get("scores", {}).get("sentimentScore")
    return _summary(run, rows, "已冻结", instant, future) | dict(
        market=projected["market_view"], linkage=linkage, breadth=run.get("breadth"), indexes=run.get("context", {}).get("indexes", []),
        sentiment=str(sentiment) if valid_score(sentiment) else None, regime=run.get("regime"),
        session_at=session["as_of"] if session else None,
        session_failures=session["coverage"]["failed"] if session else None)


def _summary(run, rows, state, instant, future):
    grouped = defaultdict(list)
    counts = Counter(r["status"] for r in rows)
    for row in rows:
        if row["streak"] is not None:
            grouped[row["streak"]].append(row["entity_id"])
    ladder = [dict(streak=n, members=grouped[n]) for n in sorted(grouped, reverse=True)]
    total = len(rows)
    coverage = {status: counts[status] for status in ("eligible", "blocked", "observe", "no_match")}
    if state == "已冻结":
        coverage.update(limit_proved=sum("limit_state" in r for r in rows),
                        close_limit=sum(r.get("limit_state") == "收盘涨停" for r in rows),
                        strong_checked=sum(r.get("unsealed_strong") is not None for r in rows),
                        unsealed_strong=sum(r.get("unsealed_strong") is True for r in rows),
                        comparisons=dict(Counter(r["comparison"] for r in rows if "comparison" in r)))
    coverage.update(total=total, matched=sum(r["matched"] is not None for r in rows),
                    indicative=sum(r["indicative"] is not None for r in rows),
                    relay=sum(map(len, grouped.values())), candidates=sum(r["candidate"] for r in rows),
                    risks=sum(len(r["risk"]) == 3 and all(s in ("block", "clear") for _, s, _ in r["risk"])
                              for r in rows), applicable=len(future["securities"]) if future else 0)
    for key in ("matched", "indicative", "relay", "risks", "applicable"):
        coverage[key + "_missing"] = total - coverage[key]
    return dict(mode=run["mode"], trade_date=run["trade_date"], batch_id=run["batch_id"],
                as_of=run["as_of"], version=run.get("version"), state=state, captured_at=instant,
                coverage=coverage, rows=rows, ladder=ladder, next_date=future and future["trade_date"],
                next_source=future and future["source"], next_known_at=future and future["known_at"],
                next_source_time=future and future["source_time"])


def _empty(run, state, instant=None):
    # No backfill. A legacy decision still has a signal link, never a computed plan.
    rows = [dict(entity_id=r["entity_id"], signal_id=r["signal_id"], name=r.get("name"), sector=r.get("sector"),
                 price=r.get("price"), status=r["status"], reasons=r.get("reasons", []), risk=r.get("risk", []),
                 hits=[], research=[], matched=None, indicative=None, streak=None, candidate=False, plan=state)
            for r in run["rows"]]
    return _summary(run, rows, state, instant, None) | dict(
        market=None, breadth=None, indexes=[], session_at=None, session_failures=None, sentiment=None)


def _exists(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='close_reviews'").fetchone()


def _digest(run_id, original, review):
    return sha256(f"{run_id}\n{original}\n{review}".encode()).hexdigest()


def capture_review(con, run_id, run, instant, session=None):
    """Called for a new run only, in archive.save's transaction."""
    if not _exists(con):
        con.execute("""CREATE TABLE close_reviews(
            run_id INTEGER PRIMARY KEY REFERENCES runs(id), frozen TEXT, digest TEXT NOT NULL)""")
        # Mark pre-existing decisions explicitly. Losing a new review cannot look like a legacy run.
        for old_id, original in con.execute("SELECT id,frozen FROM runs WHERE id<>?", (run_id,)):
            con.execute("INSERT INTO close_reviews VALUES(?,NULL,?)", (old_id, _digest(old_id, original, None)))
    original, = con.execute("SELECT frozen FROM runs WHERE id=?", (run_id,)).fetchone()
    # The archive may be written later. Do not apply either a new risk or
    # a new release retroactively to the frozen plan.
    holds = event_holds(con, run["as_of"], decision_run_id=run_id) if run["mode"] == "daily" else None
    record = _snapshot(run, _utc(instant), session, holds, con=con)
    frozen = json.dumps(record, allow_nan=False, ensure_ascii=False, sort_keys=True)
    con.execute("INSERT INTO close_reviews VALUES(?,?,?)", (run_id, frozen, _digest(run_id, original, frozen)))


def _records(con, only=None):
    if not _exists(con):
        return
    for run_id, mode, day, batch, original, frozen, digest in con.execute("""
            SELECT r.id,r.mode,r.trade_date,r.batch_id,r.frozen,c.frozen,c.digest
            FROM runs r LEFT JOIN close_reviews c ON c.run_id=r.id
            WHERE ? IS NULL OR r.id=?""", (only, only)):
        if _digest(run_id, original, frozen) != digest:
            raise ValueError("收盘复盘缺失或与原冻结记录不符")
        if frozen is not None:
            yield (mode, day, batch), json.loads(frozen)


def check_reviews(con, only=None):
    for _ in _records(con, only):
        pass


def frozen_sector_context(con, run_id, target):
    """Bound both the approved focus and the chart comparison to this capture."""
    item = next(_records(con, run_id), None)
    record = item[1] if item else {}
    approved = _frozen_focus(record) if item else set()
    return approved, _sector_history(con, target, access_at=record.get("captured_at"), before_id=run_id)


def session_blocks(con, signal=None):
    """Unreleased hard vetoes are distinct from a missing or disputed quote."""
    run_id = None
    if signal is not None:
        selected = con.execute("SELECT run_id FROM signals WHERE mode='daily' AND signal_id=?", (signal,)).fetchone()
        if not selected:
            return set()
        run_id = selected[0]
    return {r["signal_id"] for key, report in _records(con, run_id) if key[0] == "daily"
            for r in report["rows"] if r.get("risk_stop")}


def apply_linkage(con, runs, only=None):
    """Share the frozen risk notes with the decision page and the outbound guard."""
    index = {(r["mode"], r["trade_date"], r["batch_id"]): r for r in runs}
    for key, report in _records(con, only):
        if key not in index or not report.get("linkage"):
            continue
        run = index[key]
        notes = {r["signal_id"]: r for r in report["rows"]}
        for row in run["rows"]:
            original = notes.get(row["signal_id"], {})
            if original.get("sector_warnings"):
                row["sector_warnings"] = original["sector_warnings"]
            if alert := _session_warning(original):
                row["session_warning"] = alert
            if original.get("risk_stop"):
                row["risk_stop"] = original["risk_stop"]


def market_watch(con, now, stocks, *, with_deadline=False):
    """Prioritize authorised names on the next verified session only. Never add a security."""
    sectors, until, _ = session_watches(con, now, stocks)
    return (sectors, until if sectors else None) if with_deadline else sectors


def session_watches(con, now, stocks):
    """Use only yesterday's frozen candidates, revalidated against today's master."""
    empty = (set(), None, {})
    if not _exists(con):
        return empty
    day = now.astimezone(CHINA).date().isoformat()
    candidates = con.execute("""SELECT id FROM runs WHERE mode='daily' AND trade_date=? AND as_of<=? LIMIT 2""",
                             (_previous(day), _utc(now))).fetchall()
    if len(candidates) != 1:
        return empty
    key = candidates[0][0]
    record = next(_records(con, key), None)
    if not record:
        return empty
    _, review = record
    focus = _frozen_focus(review)
    if (not (focus or any(r.get("trend_watch") for r in review["rows"]))
            or review["state"] != "已冻结" or review.get("next_date") not in (None, day)
            or review["captured_at"] > _utc(now)):
        return empty
    run, = _checked_runs(con, key)
    if not run.get("authorization_until"):
        return empty
    deadline = min(parse_timestamp(run["authorization_until"]),
                   parse_timestamp(review["linkage"].get("focus_until", run["authorization_until"])))
    if now >= deadline:
        return empty
    next_stocks = (run.get("next_session") or {}).get("securities", {})
    watch, trends = set(), {}
    for row in review["rows"]:
        entity = row["entity_id"]
        trend = row.get("trend_watch")
        if ((entity not in focus and not trend) or entity not in stocks or row.get("sector_warnings")
                or _session_warning(row)):
            continue
        stock, planned = stocks[entity], next_stocks.get(entity)
        if (planned and (planned["is_st"] or not planned["tradable"])):
            continue
        if (row["name"] == stock["name"] and row["sector"] == stock["sector"]
                and Decimal(row["price"]) == stock["reference_close_cny"]
                and not stock["is_st"] and stock["tradable"] and stock["trade_status"] == "active"):
            if entity in focus:
                watch.add(entity)
            if trend and now < parse_timestamp(trend["until"]):
                trends[entity] = trend
    return watch, deadline if watch or trends else None, trends


def _later_openings(results, plans, now):
    # Match an explicit plan date to the independently frozen following session.
    # Never write the later price into a signal, its review rows or the plan.
    days = {}
    for report in results:
        if (report["state"] != "已冻结" or not report.get("captured_at")
                or _utc(report["captured_at"]) > _utc(now)):
            continue
        for row in report["rows"]:
            key = report["mode"], report["trade_date"], row["entity_id"]
            days[key] = None if key in days else (report, row)
    for report, eligible in plans:
        observed = {}
        for original in report["rows"]:
            key = original["entity_id"]
            if key not in eligible:
                continue
            item = days.get((report["mode"], report["next_date"], key))
            if not item:
                continue
            later, actual = item
            if (actual["name"] != original["name"] or actual.get("session_status") in ("冲突", "成交额待核")
                    or not actual.get("opening") or _utc(report["as_of"]) >= _utc(later["as_of"])
                    or _utc(report["captured_at"]) >= _utc(later["captured_at"])):
                continue
            observed[original["signal_id"]] = dict(actual["opening"], date=later["trade_date"],
                                                    known_at=later["captured_at"], signal_id=actual["signal_id"])
        if observed:
            report["later_openings"] = observed


def _news_window(event, review):
    """Disclose publication and actual availability separately, never infer causation."""
    close = datetime.combine(date.fromisoformat(review["trade_date"]), time(15), CHINA)
    decision = parse_timestamp(review["as_of"])
    known = max(parse_timestamp(event[k]) for k in
                ("published_at", "known_at", "received_time", "imported_at"))
    published = parse_timestamp(event["published_at"])
    return dict(event, disclosure="盘后披露" if published > close else "收盘前或收盘时披露",
                available="原判后入档" if known > decision else
                "收盘后至原判时已知" if known > close else "收盘时已知")


def review_window(db, now, demo, selection):
    """Send one immutable batch plus a directory. Keep the full API for legacy consumers."""
    if not db.exists():
        return []
    with _transaction(db, now) as (con, _):
        catalog = []
        for run in _checked_runs(con):
            if (run["mode"] == "synthetic") != demo or (
                    run["mode"] == "daily" and now < parse_timestamp(run["as_of"])):
                continue
            expired = run["mode"] == "daily" and (
                now >= daily_deadline(run["trade_date"], parse_timestamp(run["expires_at"]))
                or any(r["notification"] == "已过期" for r in run["rows"]))
            catalog.append(dict(mode=run["mode"], trade_date=run["trade_date"],
                                batch_id=run["batch_id"], as_of=run["as_of"], expired=expired,
                                catalog_only=True))
        if not catalog:
            return []
        catalog.sort(key=lambda h: (h["trade_date"], h["mode"] == "daily", _utc(h["as_of"])), reverse=True)
        index = next((i for i, h in enumerate(catalog)
                      if [h["trade_date"], h["mode"], h["batch_id"]] == selection), 0)
        head = catalog[index]

        def read(header):
            args = tuple(header[k] for k in ("mode", "trade_date", "batch_id"))
            run_id, = con.execute("SELECT id FROM runs WHERE mode=? AND trade_date=? AND batch_id=?", args).fetchone()
            return next(_checked_runs(con, run_id)), dict(_records(con, run_id)).get(args)

        original, record = read(head)
        record = record or _empty(original, "旧档未生成")
        report = dict(record, expired=head["expired"])
        catalog[index] = report
        if report.get("next_date") and original.get("next_session") and report.get("captured_at") and (
                _utc(report["captured_at"]) <= _utc(now)):
            later = [read(h)[1] for h in catalog if h["trade_date"] == report["next_date"]
                     and h["mode"] == report["mode"]]
            _later_openings([r for r in later if r], [(report, set(original["next_session"]["securities"]))], now)
        if report["mode"] == "daily":
            from .events import events_for_connection
            holds = event_holds(con, now)
            lookup = {r["signal_id"]: r for r in report["rows"]}
            for signal, row in lookup.items():
                if signal in holds:
                    row["event_hold"] = holds[signal]
            for event in events_for_connection(con, now, demo):
                row = lookup.get(event["signal_id"])
                if row and event["mode"] == report["mode"] and event["trade_date"] == report["trade_date"]:
                    row.setdefault("related_events", []).append(_news_window(event, report))
        return catalog


def public_reviews(db, now, demo):
    """Original plans stay frozen. Expiry is a separate read-time property."""
    if not db.exists():
        return []
    results, plans = [], []
    with _transaction(db, now) as (con, _):
        records = dict(_records(con))
        holds = event_holds(con, now)
        for run in _checked_runs(con):
            daily = run["mode"] == "daily"
            if (run["mode"] == "synthetic") != demo or daily and now < parse_timestamp(run["as_of"]):
                continue
            key = run["mode"], run["trade_date"], run["batch_id"]
            review = records.get(key) or _empty(run, "旧档未生成")
            expired = daily and (now >= daily_deadline(run["trade_date"], parse_timestamp(run["expires_at"]))
                                 or any(r["notification"] == "已过期" for r in run["rows"]))
            if daily:
                for row in review["rows"]:
                    if row["signal_id"] in holds:
                        row["event_hold"] = holds[row["signal_id"]]
            results.append(dict(review, expired=expired))
            if (review.get("next_date") and run.get("next_session") and review.get("captured_at")
                    and _utc(review["captured_at"]) <= _utc(now)):
                plans.append((results[-1], set(run["next_session"]["securities"])))
    if plans:
        _later_openings(results, plans, now)
    return results
