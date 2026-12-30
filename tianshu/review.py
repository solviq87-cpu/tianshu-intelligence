"""Freeze the close review with its original decision. No next-day outcome or repricing."""

from collections import Counter, defaultdict
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
import json

from contracts.daily_eligibility import valid_score
from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .facts import _CLOSURES, _scheduled_closure, snapshotter
from .journal import _checked_runs, _transaction, _utc, daily_deadline
from .market import overview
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
    if reading.get("intraday_signals"):
        facts["intraday_signals"] = reading["intraday_signals"]
    if (row["name"] != reading["name"] or row["sector"] != reading["sector"]
            or Decimal(row["prior"]) != Decimal(reading["prior"])):
        return dict(facts, session_status="冲突")
    facts["session_status"] = reading["status"]
    if reading.get("screens"):
        facts["screens"] = reading["screens"]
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
    relay = reading["relay"]
    if reading.get("kind") == "close" and reading.get("price") is not None:
        if parse_timestamp(reading["received_time"]) > cutoff:
            raise ValueError("封板回包晚于盘中快照")
        close = Decimal(row["price"])
        if (Decimal(reading["price"]) != close or relay.get("confirmed_close")
                and "upper_limit" in bar and Decimal(bar["upper_limit"]) != close):
            facts["session_status"] = "冲突"
        elif relay.get("confirmed_close") is True and relay.get("sealed") is True:
            facts.update(streak=relay["streak"], relay_at=reading["source_time"], relay_source=reading["source"])
    return facts


def _plan(row, facts, future, timely, hold):
    if row["status"] != "eligible":
        return False, "原信号未入选"
    if not timely:
        return False, "原判定已失效或缺冻结依据"
    if hold:
        return False, "原判时关联事件风险未解除" if hold == "block" else "原判时关联事件仍待核实"
    if facts["session_status"] == "成交额待核":
        return False, "缺少同口径封板成交额依据，须复核"
    if facts["session_status"] in ("风险拦截", "暂停", "冲突"):
        return False, "盘中风险或证据冲突，须复核"
    if not future:
        return False, "缺下一交易日的已知日历"
    stock = future["securities"].get(row["entity_id"])
    if stock is None:
        return False, "缺次日证券资格证据"
    if not stock["tradable"] or stock["is_st"]:
        return False, "次日不可交易或存在风险警示"
    return True, "仅列入次日复核，届时须重核交易资格、行情和风险"


def _snapshot(run, instant, session, holds=None):

    if not run.get("frozen_inputs"):
        return _empty(run, "证据不足", instant)
    day = date.fromisoformat(run["trade_date"])
    decision = parse_timestamp(run["as_of"])
    if not datetime.combine(day, time(15), CHINA) <= decision < datetime.combine(day + timedelta(days=1), time.min, CHINA):
        raise ValueError("复盘须使用当日收盘后的原判定")
    _, data = json.loads(run["frozen_inputs"], parse_float=Decimal)
    market = data["market"]
    by_key = {item["entity_id"]: item for item in data["evidence"]}
    quotes = {item["entity_id"]: item for item in data["observations"]}
    if (run["mode"] != data["mode"] or run["trade_date"] != market["trade_date"]
            or run["batch_id"] != market["batch_id"] or parse_timestamp(market["known_at"]) > decision):
        raise ValueError("复盘与冻结市场证据不符")
    future = project_next_session(market["next_session"], by_key) if "next_session" in market else None
    if future != run.get("next_session") or future and parse_timestamp(future["known_at"]) > decision:
        raise ValueError("次日计划与冻结证据不符")
    timely = run["mode"] != "daily" or instant < _utc(daily_deadline(run["trade_date"], parse_timestamp(run["expires_at"])))
    readings = _session_rows(run, session)
    snapshot = snapshotter(market)
    cutoff = parse_timestamp(session["as_of"]) if session else None
    rows = []
    for row in run["rows"]:
        entity = row["entity_id"]
        if snapshot(quotes[entity], by_key[entity], row.get("derived")) != row["snapshot_id"]:
            raise ValueError("复盘与原证券快照不符")
        facts = _intraday(row, readings.get(entity), cutoff)
        hold = holds.get(row["signal_id"]) if holds else None
        candidate, plan = _plan(row, facts, future, timely, hold)
        rows.append(dict(entity_id=entity, signal_id=row["signal_id"], name=row["name"], sector=row["sector"],
                         price=row["price"], status=row["status"], reasons=row["reasons"], risk=row["risk"],
                         hits=[rule["name"] for rule in row["rules"] if rule["hit"] is True],
                         research=[rule["name"] for rule in row.get("patterns", []) if rule["hit"] is True],
                         candidate=candidate, plan=plan, **facts))
    sentiment = market.get("scores", {}).get("sentimentScore")
    return _summary(run, rows, "已冻结", instant, future) | dict(
        market=overview(run), breadth=run.get("breadth"), indexes=run.get("context", {}).get("indexes", []),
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
    holds = (event_holds(con, run["as_of"], decision_run_id=run_id)
             if run["mode"] == "daily" and run.get("next_session") else None)
    record = _snapshot(run, _utc(instant), session, holds)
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


def public_reviews(db, now, demo):
    """Original plans stay frozen. Expiry is a separate read-time property."""
    if not db.exists():
        return []
    results = []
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
    return results
