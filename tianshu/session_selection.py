"""Freeze opening and continuous-auction candidates at receipt, without closing inputs.

The original opening-strength calculation is one input to later resonance.
Neither leaderboard establishes independent triggers, complete risk or eligibility.
"""

from decimal import Decimal
from math import ceil
import json

from contracts.daily_eligibility import valid_score
from contracts.observation import parse_timestamp
from .facts import _canonical, _check, _fingerprint, _utc
from .journal import daily_deadline
from .market import comparable, price_range
from .notice_queue import record_session, restrict_session, revise_session
from .positions import reentry_ready
from .preseal import live_preseal
from .auction import _Missing, _ordered, opening_ranking
from .daily_patterns import _count
from .momentum import momentum_ranking
from .pool_archive import _POOL_VERSION, _exists as has_bars, prior_bars
from .session_proof import confirmation, evidence_cap, scan_deadline, screen_risks
from .session import (RISK_STOP_REASONS, _source, _timeline, _reading, market_phase, phase_end,
                      validate_screen as validate_screen)
from .session_receipt import (_decode, _read_screen, _screens_exist, check_aggregates,
                              reconcile_screen as reconcile_screen, signal_chain, signal_key, signal_scan)

_NAMES = {"opening": "开盘强势", "momentum": "盘中动量", "preseal": "封板前哨"}


class _Prior:
    """Read only the names that require an adjustment, verifying each source batch once."""

    def __init__(self, con, p, rows, checked_at):
        self.con, self.rows, self.sources = con, rows, {}
        self.checked_at = checked_at
        raw = isinstance(p.get("candidates"), dict) and "raw_scan" in p["candidates"]
        self.limit = 1 if p["kind"] == "opening" else 94 if raw else 59
        self.run = dict(mode="daily" if p["mode"] == "intraday" else p["mode"],
                        trade_date=p["trade_date"], as_of=p["captured_at"])
        self.has_data = has_bars(con)

    def get(self, key, default=None):
        if not self.has_data:
            return default
        return prior_bars(self.con, self.run, self.rows[key], limit=self.limit, sources=self.sources,
                          access_at=self.checked_at)


def _preseal(con, p, permit, view, rows, histories, quotes, frozen):
    # No caller may submit a cooldown, warning list or an earlier computed state.
    from .session_receipt import opening_checkpoint

    previous = con.execute("""SELECT s.*,c.digest FROM session_screens s JOIN captures c
             USING(mode,trade_date,batch_id,as_of) WHERE s.mode=? AND s.trade_date=? AND s.kind='preseal'
             ORDER BY s.as_of DESC,s.rowid DESC LIMIT 1""", (p["mode"], p["trade_date"])).fetchone()
    state = anchor = None
    matched = any(r["auction"].get("matched") for r in view["rows"])
    if previous:
        _check(p["start"] == "continue" and p["batch_id"] == previous[2], "前哨已有前态，不可跨批或重置")
        earlier = _read_screen(previous[:6], previous[8], *previous[6:8])
        if "preseal_state" not in earlier or earlier["version"] != frozen["version"]:
            raise _Missing("前哨较早扫描缺证，无法证明冷却与触发次序")
        state = json.loads(earlier["preseal_state"], parse_float=Decimal)
        anchor = earlier.get("preseal_opening")
        if matched and not anchor:
            raise _Missing("不能用后补的开盘撮合改写前哨冷启动")
    elif p["start"] == "cold-continuous" and (matched or con.execute(
            "SELECT 1 FROM session_screens WHERE mode=? AND trade_date=? AND kind='opening' LIMIT 1",
            (p["mode"], p["trade_date"])).fetchone()):
        raise _Missing("缺前哨连续竞价冷启动依据或更早的撮合前态")
    shot = dict(captured_at=p["captured_at"], quotes=dict(count=len(quotes), items=quotes))
    events, denied, state = live_preseal(p["trade_date"], shot, rows, histories, state)
    if anchor or (not previous and p["start"] == "continue"):
        # As in the closing cold-open projection, opening strength never
        # supplies continuous-auction triggers or resets an earlier cooldown.
        frozen["preseal_opening"] = opening_checkpoint(con, p, permit, rows, quotes, frozen, anchor)
    frozen["preseal_state"] = _canonical(state)
    frozen["preseal_events"] = events
    for entity, (_, reason) in denied.items():
        frozen.setdefault("veto", {}).setdefault(entity, []).append(reason)
    labels = {"surge": "起涨", "rush": "冲板"}
    reasons = {}
    for e in events:
        if e["kind"] == "seal":
            # A board print is history, never an early warning.
            frozen.setdefault("seals", []).append(e["entity_id"])
            continue
        key = e["entity_id"]
        reasons.setdefault(key, []).append(labels[e["kind"]] + " · 源端 " + rows[key]["source_time"])
    return list(reasons.items())


def _rank(con, p, permit, view, rows, filters, frozen):
    at = parse_timestamp(p["captured_at"])
    roster = view["coverage"]["market"]
    if (not roster or not roster["valid"] or roster["absent"] or roster["outside"]
            or roster["total"] != len(rows) or _count(p["universe_count"]) != len(rows)
            or _count(p["observed_count"]) != sum(v["trade_status"] != "suspended"
                                                       for v in permit["master"]["securities"].values())):
        raise _Missing("缺同刻独立完整名册或原扫描覆盖未核齐")
    for k in ("calendar", "master", "market_roster"):
        if parse_timestamp(permit[k]["known_at"]) > at:
            raise _Missing("筛选时日历或名册尚不可知")
    if any(v["trade_status"] == "suspended" and v["tradable"]
           for v in permit["master"]["securities"].values()):
        raise _Missing("名册停牌与交易资格相互矛盾，不能缩减取价范围")
    eligible_rows = {k: r for k, r in rows.items()
                     if permit["master"]["securities"][k]["trade_status"] != "suspended"}
    if not eligible_rows:
        raise _Missing("无可核的当日交易范围")
    if len(eligible_rows) != len(rows):
        frozen["excluded_suspended"] = len(rows) - len(eligible_rows)
        rows = eligible_rows
    histories = _Prior(con, p, rows, frozen["checked_at"])
    if p["kind"] == "opening":
        return opening_ranking(p, rows, histories)
    # Bind each aggregate quote to an actual receipt. A later tick cannot
    # inherit the speed, funds or ranking attached to a previous price.
    quotes = []
    for raw in _ordered(p["quotes"], rows.keys()):
        item = dict(raw)
        key = item["entity_id"]
        row = rows[key]
        if (not row["price"] or row.get("kind") != "trade"
                or parse_timestamp(row["source_time"]) != parse_timestamp(item["source_time"])):
            raise _Missing("未核齐同股同刻实报成交，不能借用其他时刻报价")
        _check(item.pop("observation_id") == row["observation_id"]
               and parse_timestamp(item["received_time"]) == parse_timestamp(row["received_time"]),
               "动量行情未对应原成交回包")
        details, earlier = row.get("trade_detail", ((), ()))
        _check(all(comparable(raw, item) for raw in details)
               and all(comparable(raw, item, later=True) for raw in earlier),
               "筛选量额、高低价或换手与实收冲突")
        _check(price_range(item, permit["master"]["securities"][key]), "筛选成交区间超出当日涨跌停范围")
        matched = row["auction"].get("matched")
        if matched:
            _check(item["open_cny"] in (None, Decimal(matched["price"])), "动量开盘价与实际撮合冲突")
        upper = permit["master"]["securities"][key].get("limit_up_cny")
        _check(upper is None or item["upper_limit_cny"] in (None, upper), "盘中涨停价与当日名册冲突")
        if p["kind"] == "preseal":
            stock = permit["master"]["securities"][key]
            _check(item["is_st"] is stock["is_st"] and item["tradable"] is stock["tradable"],
                   "前哨交易状态与当时名册冲突")
        quotes.append(item)
    if p["kind"] == "preseal":
        return _preseal(con, p, permit, view, rows, histories, quotes, frozen)
    data = dict(p, quotes=dict(count=len(quotes), items=quotes))
    ranked, _ = momentum_ranking(data, rows, rows, histories, filters)
    return [(row["entity_id"], reasons) for row, reasons in ranked]


def _key(snapshot):
    packet = snapshot["screen"]["payload"]
    return (snapshot["mode"], snapshot["trade_date"], snapshot["batch_id"], _utc(snapshot["as_of"]),
            packet["kind"], _utc(packet["captured_at"]))


def _latest_screen(con, p, cutoff=None):
    """A clearance that was checked later must not release an earlier stop."""
    if not _screens_exist(con):
        return {}
    for previous in con.execute("""SELECT s.*,c.digest FROM session_screens s JOIN captures c
            USING(mode,trade_date,batch_id,as_of) WHERE s.mode=? AND s.trade_date=?
            AND (? IS NULL OR s.as_of<=?) ORDER BY s.as_of DESC,s.rowid DESC""",
            (p["mode"], p["trade_date"], cutoff, cutoff)):
        earlier = _read_screen(previous[:6], previous[8], *previous[6:8])
        if cutoff is None or _utc(earlier["checked_at"]) <= cutoff:
            return earlier
    return {}


def _risk_history(con, p, cutoff=None):
    """Share the latest carried vetoes with the scheduler as well as the next screen."""
    earlier = _latest_screen(con, p, cutoff)
    return earlier.get("risk_stops", {}), earlier.get("risk_gaps", {})


def unresolved_stops(con, view, now):
    """Keep an unresolved veto without borrowing another batch's ranking or prices."""
    mode, day = view["mode"], view["trade_date"]
    scope = dict(mode="intraday" if mode == "daily" else mode, trade_date=day)
    latest = _latest_screen(con, scope, _utc(now))
    result = {}
    for key, (known, source) in latest.get("risk_stops", {}).items():
        reasons = latest.get("veto", {}).get(key) or ["既有硬风险缺后续实报与更新依据"]
        _check(set(reasons) <= RISK_STOP_REASONS, "盘中硬风险原因与原规则不符")
        result[key] = dict(trade_date=day, entity_id=key, known_at=known,
                           source_time=source, checked_at=latest["checked_at"], reasons=reasons)
    return result


def _risk_stops(con, p, rows, frozen, risk, records):
    """An older or same-print clearance cannot cancel a hard veto before the first signal."""
    stops, gaps = _risk_history(con, p)
    veto = frozen.get("veto", {})
    clear = []
    if risk:
        known = _utc(risk["known_at"])
        for key, item in risk["securities"].items():
            source = _utc(item["source_time"])
            row = rows[key]
            if row.get("source_time") and not veto.get(key):
                if _utc(row["source_time"]) != source:
                    _check(any(veto.values()), "盘中风险与成交时点不符")
                    # A stale clearance cannot cancel a valid hard stop on
                    # another security or extend the old decision.
                    continue
            if not valid_score(item.get("riskScore")) or any(pair[0] != "clear" for pair in records[key].values()):
                gaps[key] = max(known, gaps.get(key, known))
                continue
            if key in gaps and known <= gaps[key]:
                continue
            gaps.pop(key, None)
            clear.append(key)
            if key in stops and known > stops[key][0] and source > stops[key][1]:
                del stops[key]
        frozen["risk_until"] = _utc(risk["valid_until"])
        frozen["market_veto"] = (risk.get("market_risk") or {}).get("blocked") is True
        for key, reasons in veto.items():
            if not reasons:
                continue
            source = _utc(rows[key].get("source_time") or p["captured_at"])
            former = stops.get(key, [known, source])
            stops[key] = [max(former[0], known), max(former[1], source)]
    if stops:
        frozen["risk_stops"] = stops
        for key in stops.keys() & rows.keys():
            if not veto.get(key):
                frozen.setdefault("veto", {})[key] = ["既有硬风险缺后续实报与更新依据"]
    if gaps:
        frozen["risk_gaps"] = gaps
    frozen["risk_clear"] = clear


def _freeze(con, snapshot, permit, view, now):
    p = snapshot["screen"]["payload"]
    kind, stamp = p["kind"], p["captured_at"]
    phase = market_phase(parse_timestamp(stamp))
    instant = now if view["mode"] == "intraday" else parse_timestamp(view["as_of"])
    label = _NAMES[kind]
    if kind == "momentum":
        board = {"all": "原全板", "main": "主板", "gem": "创业板"}[p["board"]]
        label += f" · {board}前 {p['max_items']}"
    frozen = dict(name=label, phase=phase, captured_at=stamp, checked_at=instant.isoformat(),
                  valid_until=p["valid_until"], version=_POOL_VERSION, count=None, entries=[], filters={})
    rows = {r["entity_id"]: dict(r, signal_id=r["entity_id"]) for r in view["rows"]}
    filters = []
    risk, records = screen_risks(p, permit, _source)
    holds = _holds(con, view, instant) if risk or "signal_policy" in permit else {}
    if risk:
        # A market veto applies to prior signals even if no stock remains ranked.
        frozen["veto"] = {key: [name + "硬风险" for name, pair in
                                zip(("市场", "板块", "公告"), states.values()) if pair[0] == "block"]
                           for key, states in records.items()}
        for key, details in risk["securities"].items():
            score = details.get("riskScore")
            if type(score) in (int, Decimal) and score >= 85:
                frozen["veto"][key].append("个股风险分达到85")
        sectors = {rows[k]["sector"] for k, state in records.items() if state["sector"][0] == "block"}
        frozen["sector_veto"] = sorted(sectors)
        for key, row in rows.items():
            if row["sector"] in sectors and "板块硬风险" not in frozen["veto"].get(key, []):
                frozen["veto"].setdefault(key, []).append("板块硬风险")
        if (risk.get("market_risk") or {}).get("blocked") is True:
            for key in rows:
                reasons = frozen["veto"].setdefault(key, [])
                if "市场硬风险" not in reasons:
                    reasons.append("市场硬风险")
    _risk_stops(con, p, rows, frozen, risk, records)
    try:
        ranked = _rank(con, p, permit, view, rows, filters, frozen)
        items = {q["entity_id"]: q for q in p["opening" if kind == "opening" else "quotes"]["items"]}
        if kind != "opening":
            check_aggregates(con, p, items.values(), snapshot["observations"])
        scan_end = scan_deadline(p, items, rows)
        if scan_end:
            frozen["scan_end"] = _utc(scan_end)
        for rank, (key, why) in enumerate(ranked, 1):
            row = rows[key]
            receipt = row["auction"]["matched"] if kind == "opening" else row
            frozen["entries"].append(dict(entity_id=key, rank=rank, reasons=why,
                                          timely=bool(row["timely"] and row["observation_id"] == receipt["observation_id"]),
                                          **{k: receipt[k] for k in ("observation_id", "price", "source",
                                                                     "source_time", "received_time")}))
            if "signal_policy" in permit or risk:
                hit = frozen["entries"][-1]
                hold = holds.get(key)
                if frozen.get("veto", {}).get(key):
                    hold = "block"
                hit["decision"] = confirmation(snapshot, permit, view, row, hit, items[key], risk, records.get(key),
                                               hold, instant, phase_end(parse_timestamp(stamp)), scan_end)
                if key in frozen.get("risk_gaps", {}) and hit["decision"]["status"] == "eligible":
                    hit["decision"].update(status="observe", reasons=["先前风险证据不完整，缺少较新核对依据"])
        frozen["count"] = len(ranked)
    except _Missing as gap:
        frozen["gap"] = str(gap)
    for result in filters:
        frozen["filters"][result["signal_id"]] = {k: result[k] for k in ("hit", "reasons")}
    return frozen


def capture_screen(con, snapshot, permit, view, now, digest):
    con.execute("""CREATE TABLE IF NOT EXISTS session_screens(
        mode TEXT, trade_date TEXT, batch_id TEXT, as_of TEXT, kind TEXT, captured_at TEXT,
        frozen TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(mode,trade_date,batch_id,as_of),
        UNIQUE(mode,trade_date,batch_id,kind,captured_at),
        FOREIGN KEY(mode,trade_date,batch_id,as_of) REFERENCES captures(mode,trade_date,batch_id,as_of))""")
    key = _key(snapshot)
    previous = con.execute("""SELECT max(captured_at) FROM session_screens
        WHERE mode=? AND trade_date=? AND batch_id=? AND kind=?""", (*key[:3], key[4])).fetchone()[0]
    _check(not previous or previous < key[5], "已留存相同或更新的筛选，不得重放、回填或覆盖")
    try:
        result = _freeze(con, snapshot, permit, view, now)
    except (KeyError, TypeError, AttributeError, ArithmeticError, OverflowError, RecursionError) as exc:
        raise ValueError("盘中筛选证据格式不符") from exc
    frozen = _canonical(result)
    con.execute("INSERT INTO session_screens VALUES(?,?,?,?,?,?,?,?)",
                (*key, frozen, _fingerprint([*key, digest, frozen])))
    return result


def check_screens(con, decode):
    present = _screens_exist(con)
    for record in con.execute("SELECT * FROM captures"):
        snapshot, _ = decode(record)
        screen = None
        if present:
            screen = con.execute("""SELECT * FROM session_screens WHERE
                mode=? AND trade_date=? AND batch_id=? AND as_of=?""", record[:4]).fetchone()
        _check(bool(screen) == ("screen" in snapshot), "筛选留档与原观测不成对")
        if screen:
            _check(screen[:6] == _key(snapshot), "筛选未对应原批")
            _read_screen(screen[:6], record[4], *screen[6:])


def _holds(con, view, now):
    if view["mode"] != "intraday":
        return {}
    from .events import events_for_connection
    holds = {}
    for event in events_for_connection(con, now, False):
        if (event["mode"] == "daily" and event["current"] and event["hold"]
                and event["trade_date"] <= view["trade_date"] and parse_timestamp(event["known_at"]) <= now):
            if holds.get(event["entity_id"]) != "block":
                holds[event["entity_id"]] = event["hold"]
    return holds


def _condition(view, row, screen, entry, hold, now):
    if hold == "block" or row.get("risk_stop") or row["status"] in ("暂停", "风险拦截"):
        return "风险拦截"
    if row["status"] == "冲突":
        return "报价冲突"
    if hold:
        return "事件待核"
    if screen["count"] is None:
        return "证据待补"
    if not entry:
        return "本帧无新增触发" if screen["name"] == _NAMES["preseal"] else "已退出本榜"
    if view["mode"] != "intraday":
        return "回放观察"
    if view["phase"] != screen["phase"] or now >= parse_timestamp(screen["valid_until"]):
        return "窗口已结束"
    if row.get("observation_id") != entry["observation_id"]:
        return "报价已变，待重新筛选"
    market = view["coverage"]["market"]
    if not market or not market["valid"] or market["absent"] or market["outside"]:
        return "名册待核"
    if not (row["timely"] and entry["timely"]):
        return "报价时效待核"
    if row["reasons"]:
        return "风险待核"
    return "原报价仍及时，资格待核"


def apply_screens(con, view, now):
    """Project immutable hits and their first prices. Never recalculate a score on read."""
    # A code-level hold also applies without a screen or hit. Keep the quote
    # status and price independent for valuation, even if the name has changed.
    holds = _holds(con, view, now)
    stops = unresolved_stops(con, view, now)
    for row in view["rows"]:
        if hold := holds.get(row["entity_id"]):
            row["event_hold"] = hold
        entity = row["entity_id"]
        if entity in stops:
            row["risk_stop"] = stops[entity]
            row["reasons"] = list(dict.fromkeys([*row["reasons"], *stops[entity]["reasons"]]))
            row.pop("level_watch", None)
    if not _screens_exist(con):
        return
    scope = view["mode"], view["trade_date"], view["batch_id"]
    groups = {}
    for record in con.execute("""SELECT s.*,c.digest FROM session_screens s JOIN captures c
            USING(mode,trade_date,batch_id,as_of) WHERE s.mode=? AND s.trade_date=?
            AND s.batch_id=? AND s.as_of<=? ORDER BY s.as_of""", (*scope, _utc(view["as_of"]))):
        item = _read_screen(record[:6], record[8], *record[6:8])
        if parse_timestamp(item["checked_at"]) > now:
            continue
        first = groups.setdefault((item["name"], item["phase"], item["version"]), {})
        first["latest"] = item
        hits = first.setdefault("first", {})
        for entry in item["entries"]:
            hits.setdefault(entry["entity_id"], (item["captured_at"], item["checked_at"], entry))
    if not groups:
        return
    rows = {r["entity_id"]: r for r in view["rows"]}
    view["screens"] = []
    for group in groups.values():
        latest = group["latest"]
        current = {e["entity_id"]: e for e in latest["entries"]}
        summary = {k: v for k, v in latest.items() if k in
                   ("name", "phase", "captured_at", "checked_at", "valid_until", "version", "count",
                    "gap", "excluded_suspended", "seals")}
        summary["order"] = list(current)
        view["screens"].append(summary)
        for key, decision in latest["filters"].items():
            if key not in current:
                rows[key].setdefault("prefilters", []).append(dict(name=latest["name"], phase=latest["phase"],
                                                                  reasons=decision["reasons"]))
        for key, (at, checked, original) in group["first"].items():
            row, entry = rows[key], current.get(key)
            state = _condition(view, row, latest, entry, holds.get(key), now)
            assessment = entry and entry.get("decision")
            if assessment and state == "原报价仍及时，资格待核":
                state = {"blocked": "风险拦截", "observe": "证据待补", "no_match": "量价未同时达标",
                         "eligible": "同一窗口已留痕，重入待核"}[assessment["status"]]
            row.setdefault("screens", []).append(dict(
                name=latest["name"], phase=latest["phase"], version=latest["version"], state=state, formal=False,
                first_at=at, first_price=original["price"], first_rank=original["rank"],
                first_checked_at=checked, first_source_time=original["source_time"],
                first_received_time=original["received_time"],
                first_reasons=original["reasons"], latest_at=latest["captured_at"],
                rank=entry["rank"] if entry else None, reasons=entry["reasons"] if entry else []))
            if assessment:
                row["screens"][-1]["confirmation"] = {k: v for k, v in assessment.items() if k not in ("event_id", "evidence_end")}
    apply_signals(con, view, now)


def _current(con, day, *, include_changes=False):
    """Read each existing version once. A closing verdict cannot date a prior withdrawal."""
    current, changes = {}, {}
    for item in signal_chain(con, day):
        key = item["signal_id"]
        current[key] = item
        if (include_changes and item["kind"] in ("withdrawal", "risk", "recovery")
                and "close" not in item["origin"] and "exclusion" not in item["origin"]):
            change = dict(version=item["version"], state=item["status"], known_at=item["known_at"],
                          source_time=item.get("reset_at") or item.get("source_time"), price=item.get("price"))
            changes.setdefault(key, []).append(change)
    for key, trail in changes.items():
        current[key] = dict(current[key], changes=trail)
    return current


def signal_anchors(current, batch, phase):
    """Old prints may still affect a live trigger or its recovery clock."""
    return {s["entity_id"]: parse_timestamp(s.get("reset_at") or s["source_time"])
            for s in current.values() if s["batch_id"] == batch and s["first"]["phase"] == phase
            and (s["status"] == "有效" or s.get("reset_at"))}


def _actionable(s, now):
    return (s["status"] == "有效" and not s["expired"]
            and s["known_at"] <= _utc(now) < s["expires_at"])


def _compatible(original, other):
    # Only a matching, independently confirmed trigger may share a signal.
    return (other.get("status") == "eligible"
            and original["version"] == other["version"]
            and original["minimum_shares"] == other["minimum_shares"]
            and all(Decimal(original[k]) == Decimal(other[k]) for k in ("price_cny", "invalid_below_cny")))


def _may_reenter(prior, policy, hit, now, resets):
    # Missing measurements, a different batch, a halt or a risk withdrawal
    # must never be interpreted as a witnessed price reset.
    rule = policy.get("reentry")
    first, evidence = prior["first"], hit["decision"]
    if (not rule or prior["status"] != "已撤回" or not prior.get("reset_at")
            or first["policy"] != _fingerprint(policy) or prior["batch_id"] != policy["batch_id"]
            or not _compatible(first["decision"], evidence)
            or hit["observation_id"] == first["observation_id"]
            or evidence.get("event_id") and evidence["event_id"] == prior.get("trigger_id")):
        return False
    args = rule, "above", evidence["price_cny"]
    if not resets:
        return False
    reset = resets[-1]  # chronological tape: a later dip invalidates the earlier recovery clock
    at = parse_timestamp(reset["source_time"])
    checked = max(parse_timestamp(reset["received_time"]), parse_timestamp(prior["known_at"]))
    return (parse_timestamp(evidence.get("event_at", hit["source_time"])) > at
            and reentry_ready(*args, at, reset["price"], parse_timestamp(hit["source_time"]))
            and reentry_ready(*args, checked, reset["price"], now))


def _crossed(prior, packets, permit, now, con, scans):
    """A rebound in the same response cannot erase an intervening loss of validity."""
    key = prior["entity_id"]
    first = prior["first"]
    anchor = parse_timestamp(prior.get("reset_at") or prior["source_time"])
    security = permit["master"]["securities"][key]
    tape, broken = [], False
    quote = None
    for packet in packets:
        p = packet["payload"]
        if not p or p["kind"] not in ("trade", "matched") or p["phase"] != first["phase"]:
            continue
        instant = parse_timestamp(packet["source_time"])
        if "trade_detail" in p and prior["status"] == "有效":
            # The trigger might have arrived as a price-only tick. A later
            # disclosure must also agree with its frozen cumulative scan.
            if quote is None:
                quote = signal_scan(con, prior, scans)[key]
            detail = p["trade_detail"]
            if instant < anchor:
                broken |= not comparable(detail, quote, later=True)
            else:
                broken |= not comparable(quote, detail, later=instant > anchor)
        if instant >= anchor:
            tape.append(_reading(packet, security, prior["trade_date"], prior["batch_id"],
                                 "intraday", set(permit["sources"]), now))
    points = []
    for (stamp, received, _, quality, end, info), conflict in _timeline(tape, now)[1]:
        if conflict or quality != "available" or received >= end:
            broken = True
        elif Decimal(info["price"]) < Decimal(first["decision"]["invalid_below_cny"]):
            points.append(info)
    return points, broken


def _changed_scan(quotes, snapshot, permit, now):
    """Recheck the facts behind a ranking without ranking new prices as old ones."""
    stocks = permit["master"]["securities"]
    sources = set(permit["sources"])
    receipts = {}
    stamps = {k: parse_timestamp(q["source_time"]) for k, q in quotes.items()}
    for packet in snapshot["observations"]:
        p = packet["payload"]
        key = packet["entity_id"]
        if key not in quotes or not p or p["kind"] not in ("trade", "matched"):
            continue
        quote = quotes[key]
        stamp = parse_timestamp(packet["source_time"])
        anchor = stamps[key]
        detail = p.get("trade_detail")
        if stamp != anchor:
            # A different price at a new time is ordinary. A reversal in
            # cumulative facts contradicts the scan even if the price rose.
            if detail:
                earlier, later = (detail, quote) if stamp < anchor else (quote, detail)
                if not comparable(earlier, later, later=True):
                    return True
            continue
        if (p["price_cny_unadjusted"] != quote["price_cny"] or not comparable(detail, quote)):
            return True
        reading = _reading(packet, stocks[key], snapshot["trade_date"], snapshot["batch_id"],
                           "intraday", sources, now)
        receipts.setdefault(key, []).append(reading)
    if receipts.keys() != quotes.keys():
        return True
    for values in receipts.values():
        (_, conflict), = _timeline(values, now)[1]
        if conflict:
            return True
    return False


def update_signals(con, snapshot, permit, view, screen, now, digest):
    """Apply new observations in the same transaction as the tape and the owner's queue."""
    day, batch, phase = view["trade_date"], view["batch_id"], view["phase"]
    previous = _current(con, day)
    if not previous and not screen:
        return
    rows = {r["entity_id"]: r for r in view["rows"]}
    hits = {e["entity_id"]: e for e in screen["entries"]} if screen else {}
    origin = dict(capture=digest, as_of=_utc(view["as_of"]), batch=batch)
    veto = screen.get("veto", {}) if screen else {}
    holds = _holds(con, view, now) if previous else {}
    cleared = set(screen["risk_clear"]) if screen else set()
    active = {s["entity_id"]: [] for s in previous.values() if s["status"] == "有效" or s.get("reset_at")}
    if active:
        for packet in snapshot["observations"]:
            if packet["entity_id"] in active:
                active[packet["entity_id"]].append(packet)
    suspended, resets, scans, revised = set(), {}, {}, {}
    for prior in previous.values():
        entity = prior["entity_id"]
        row = rows.get(entity)
        if prior["batch_id"] == batch:
            restrict_session(con, prior, now, permit["valid_until"])
        if prior["status"] in ("风险撤回", "收盘撤回"):
            continue
        if not row:
            if screen and (screen.get("market_veto") or prior["first"]["sector"] in screen.get("sector_veto", [])):
                reason = "市场硬风险" if screen.get("market_veto") else "板块硬风险"
                revise_session(con, now, prior, "risk", origin, "风险撤回", [reason], until=permit["valid_until"])
            elif _actionable(prior, now) and (view["coverage"].get("market") or {}).get("valid"):
                revise_session(con, now, prior, "review", origin, "暂停待核", ["后续批次未覆盖原证券"],
                               until=permit["valid_until"])
            continue
        first = prior["first"]
        # Price and ranking are not portable across batches. A contradictory
        # quote or a hard veto can only restrict an existing opportunity.
        same = prior["batch_id"] == batch and first["phase"] == phase
        reasons = veto.get(entity, [])
        price = row.get("price")
        options = dict(price=price, until=permit["valid_until"])
        hard = row["status"] in ("风险拦截", "暂停") or holds.get(entity) == "block"
        if hard or reasons:
            revise_session(con, now, prior, "risk", origin, "风险撤回",
                           reasons or row["reasons"] or ["原事件仍有硬风险"], **options)
            continue
        if prior["status"].startswith("收盘"):
            continue
        if not same:
            if _actionable(prior, now):
                revise_session(con, now, prior, "review", origin, "暂停待核", ["批次或交易阶段已切换"],
                               until=permit["valid_until"])
                continue
            # A receipt can cross lunch or the closing boundary. Only a loss
            # inside the original window can still restrict that same batch.
            if prior["batch_id"] != batch or prior["status"] != "有效":
                continue
            # Avoid revalidating a whole earlier scan at every afternoon tick.
            floor = Decimal(first["decision"]["invalid_below_cny"])
            start, end = map(parse_timestamp, (prior["source_time"], prior["expires_at"]))
            if not any((p := tick["payload"]) and p["phase"] == first["phase"]
                       and p["kind"] in ("trade", "matched") and p["price_cny_unadjusted"] < floor
                       and start <= parse_timestamp(tick["source_time"]) < end for tick in active[entity]):
                continue
        if prior["status"] != "有效" and not prior.get("reset_at"):
            continue
        dips, broken = _crossed(prior, active[entity], permit, now, con, scans)
        if same:
            resets[entity] = dips
        if _actionable(prior, now):
            original = prior["origin"]["capture"]
            if original not in revised:
                revised[original] = _changed_scan(signal_scan(con, prior, scans), snapshot, permit, now)
            broken |= revised[original]
        if dips and prior["status"] == "有效":
            reset = dips[0]
            if not same and parse_timestamp(reset["source_time"]) >= parse_timestamp(prior["expires_at"]):
                continue
            level = first["decision"]["invalid_below_cny"]
            allow_reset = same and not broken and row["timely"] and not row["reasons"]
            revise_session(con, now, prior, "withdrawal", origin, "已撤回",
                           [f"实报低于原失效价 {level} 元"], price=reset["price"], source_time=reset["source_time"],
                           reset_at=reset["source_time"] if allow_reset else None,
                           trigger_id=prior.get("trigger_id"), until=permit["valid_until"])
            continue
        if not same:
            continue
        roster = view["coverage"]["market"]
        complete = roster and roster["valid"] and not roster["absent"] and not roster["outside"]
        if (broken or not complete or row["status"] == "冲突" or not row["timely"]
                or holds.get(entity) or row["reasons"]):
            suspended.add(entity)
            if _actionable(prior, now) or prior.get("reset_at"):
                # Never upgrade an actual price withdrawal to a mere pause.
                status = "已撤回" if prior["status"] == "已撤回" else "暂停待核"
                revise_session(con, now, prior, "review", origin, status,
                               row["reasons"] or (["实收量价或时效与原入选依据不符"] if broken else
                                                  ["名册、报价、校时或事件待核"]), **options)
            continue
        if prior["status"] != "有效":
            continue
        evidence_end = prior["evidence_end"]
        if screen:
            if entity not in cleared or not screen.get("scan_end"):
                if _actionable(prior, now):
                    revise_session(con, now, prior, "review", origin, "暂停待核",
                                   ["本次扫描量价、公告或风险覆盖未核齐"], **options)
                continue
            evidence_end = min(evidence_end, screen["risk_until"], screen["scan_end"])
        cap = evidence_cap(snapshot, permit, evidence_end, row)
        if screen and (entity in hits or screen["name"] == first["name"]):
            hit = hits.get(entity)
            check = hit.get("decision", {}) if hit else {}
            if _compatible(first["decision"], check):
                cap = min(cap, parse_timestamp(check["expires_at"]))
            elif screen["name"] != first["name"]:
                # Independent missing conditions or a different strategy floor
                # cannot cancel a valid hit. Shared risk and time were checked above.
                pass
            elif screen["count"] is None or (hit and check.get("status") != "eligible"):
                if check.get("status") in ("blocked", "no_match"):
                    revise_session(con, now, prior, "withdrawal", origin, "已撤回", check["reasons"], **options)
                elif _actionable(prior, now):
                    revise_session(con, now, prior, "review", origin, "暂停待核",
                                   check.get("reasons") or ["本次筛选证据不足"], **options)
            elif not hit and first["name"] != _NAMES["preseal"]:
                revise_session(con, now, prior, "withdrawal", origin, "已撤回", ["本次已退出原榜"], **options)
        restrict_session(con, prior, now, cap)
    if not screen or screen["phase"] != phase:
        return
    for entity, hit in hits.items():
        check = hit.get("decision", {})
        if entity in suspended or check.get("status") != "eligible":
            continue
        key = signal_key(day, entity, phase)
        prior = previous.get(key)
        policy = permit["signal_policy"]
        if prior and not _may_reenter(prior, policy, hit, now, resets.get(entity, [])):
            continue
        values = dict(price=hit["price"], volume_shares=check["volume_shares"], amount_cny=check["amount_cny"],
                      observation_id=hit["observation_id"], evidence_end=check["evidence_end"],
                      source_time=hit["source_time"], trigger_id=check.get("event_id"))
        if prior:
            revise_session(con, now, prior, "recovery", origin, "有效", ["已核回撤及冷却，重新满足原量价条件"],
                           until=check["expires_at"], **values)
            continue
        end = daily_deadline(day, parse_timestamp(permit["valid_until"]))
        first = dict(name=screen["name"], phase=phase, rank=hit["rank"], reasons=hit["reasons"],
                     policy=_fingerprint(policy), decision=check, checked_at=_utc(now),
                     rules=screen["version"], authorized_until=_utc(end), security=rows[entity]["name"],
                     sector=rows[entity]["sector"], prior=rows[entity]["prior"], **values)
        details = dict(first=first, origin=origin, status="有效", reasons=check["reasons"], **values)
        record_session(con, now, day=day, batch=batch, entity=entity, key=key, prior=None, kind="selection",
                       until=check["expires_at"], details=details)


def _summary(s, now):
    first = s["first"]
    active = _actionable(s, now)
    return dict(signal_id=s["signal_id"], version=s["version"], name=first["name"], phase=first["phase"],
                state="已过期" if s["status"] == "有效" and not active else s["status"],
                first_price=first["price"], first_at=first["checked_at"], first_rank=first["rank"],
                first_reasons=first["reasons"], first_source_time=first["source_time"],
                price=s["price"], known_at=s["known_at"], expires_at=s["expires_at"], reasons=s["reasons"],
                rule_version=first["decision"]["version"], invalid_below_cny=first["decision"]["invalid_below_cny"],
                formal=active, changes=s.get("changes", []))


def apply_signals(con, view, now, *, anchors=None):
    if view["mode"] != "intraday":
        return
    rows = {r["entity_id"]: r for r in view["rows"]}
    current = _current(con, view["trade_date"], include_changes=True)
    if anchors is not None:
        anchors.clear()
        anchors.update(signal_anchors(current, view["batch_id"], view["phase"]))
    for s in current.values():
        row = rows.get(s["entity_id"])
        if not row or s["batch_id"] != view["batch_id"] or s["known_at"] > _utc(now):
            continue
        summary = _summary(s, now)
        if summary["formal"]:
            roster = view["coverage"]["market"]
            if (not roster or not roster["valid"] or roster["absent"] or roster["outside"]
                    or not row["timely"] or row.get("event_hold") or row["reasons"]
                    or summary["phase"] != view["phase"]):
                summary.update(formal=False, state="暂停待核")
            else:
                row["formal"] = view["formal"] = True
                remaining = ceil((parse_timestamp(summary["expires_at"]) - now).total_seconds() * 1000)
                view["refresh_after_ms"] = min(view.get("refresh_after_ms", remaining), remaining)
        row.setdefault("intraday_signals", []).append(summary)
        for item in row.get("screens", []):
            proof = item.get("confirmation", {})
            compatible = _compatible(s["first"]["decision"], proof)
            if item["phase"] == summary["phase"] and (item["name"] == summary["name"] or compatible):
                item.update(signal_id=s["signal_id"], signal_version=s["version"],
                            formal=summary["formal"], state=summary["state"])


def reconcile_signals(con, run, session, now):
    """Check the original levels against the final unadjusted bar, without rewriting any hit."""
    if run["mode"] != "daily" or not session:
        return
    day = run["trade_date"]
    latest, observations = {}, {}
    for s in signal_chain(con, day):
        latest[s["signal_id"]] = s
        if s["status"] == "有效":
            observations.setdefault(s["signal_id"], []).append(s)
    if not latest:
        return
    closing = {r["entity_id"]: r for r in run["rows"]}
    excluded = {r["entity_id"]: r for r in run.get("excluded", [])}
    readings = {r["entity_id"]: r for r in session["rows"]}
    tape, conflicts = None, {}
    stamp = _utc(session["as_of"])

    def disputed(signal):
        # Expiry ends live monitoring, not the audit of a ranking's inputs.
        # Use only the cumulative tape already selected at this decision.
        nonlocal tape
        origin = signal["origin"]
        if stamp == origin["as_of"]:
            return False
        if tape is None:
            record = con.execute("""SELECT * FROM captures WHERE mode='intraday' AND trade_date=?
                    AND batch_id=? AND as_of=?""", (day, run["batch_id"], stamp)).fetchone()
            _check(record and stamp <= _utc(run["as_of"]), "收盘复核缺少同批盘中依据")
            tape = _decode(record)
        digest = origin["capture"]
        if digest not in conflicts:
            quotes = signal_scan(con, signal, {})
            conflicts[digest] = _changed_scan(quotes, *tape, parse_timestamp(run["as_of"]))
        return conflicts[digest]

    for prior in latest.values():
        entity = prior["entity_id"]
        row = closing.get(entity)
        if prior["batch_id"] != run["batch_id"] or prior["known_at"] > _utc(run["as_of"]):
            continue
        if entity in excluded:
            item = excluded[entity]
            revise_session(con, now, prior, "withdrawal", dict(exclusion=_fingerprint(item)), "收盘撤回",
                           [item["reason"] + "，与盘中成交存在冲突，停止沿用"], until=run["expires_at"])
            continue
        if not row or entity not in readings:
            continue
        first, bar = prior["first"], row.get("bar", {})
        trigger = first["decision"]
        price = Decimal(row["price"])
        origin = dict(close=row["signal_id"], snapshot=row["snapshot_id"])
        if (prior["status"] in ("风险撤回", "已撤回") or row["status"] == "blocked" or readings[entity].get("risk_stop")
                or readings[entity].get("event_hold") == "block"):
            kind, status, reason = "withdrawal", "收盘撤回", "原判已撤回或收盘有硬风险，不恢复机会"
        elif (row["name"] != first["security"] or row["sector"] != first["sector"]
              or Decimal(row["prior"]) != Decimal(first["prior"])
              or row["status"] == "observe" or readings[entity].get("event_hold")
              or readings[entity]["status"] in ("冲突", "成交额待核")
              or prior["kind"] == "review" or not row.get("amount")
              or not all(bar.get(k) for k in ("high", "low", "volume"))):
            kind, status, reason = "review", "收盘待核", "身份、量价或风险证据不足"
        elif any(not Decimal(bar["low"]) <= Decimal(s["price"]) <= Decimal(bar["high"])
                 or Decimal(bar["volume"]) < s["volume_shares"] or Decimal(row["amount"]) < Decimal(s["amount_cny"])
                 or first["phase"] == "开盘撮合" and Decimal(bar["open"]) != Decimal(s["price"])
                 for s in observations[prior["signal_id"]]):
            kind, status, reason = "correction", "收盘更正", "原入选价量与完整日线冲突，停止沿用"
        elif (price < Decimal(trigger["price_cny"]) or Decimal(bar["volume"]) < trigger["minimum_shares"]
              or row["status"] == "no_match"):
            kind, status, reason = "withdrawal", "收盘撤回", "完整日线未同时保留原量价及策略条件"
        elif any(disputed(s) for s in observations[prior["signal_id"]]):
            kind, status, reason = "review", "收盘待核", "后续实报与原筛选量价冲突，暂停沿用"
        else:
            kind, status, reason = "correction", "收盘确认", "日线策略、原量价及风险复核通过，保留首次判断"
        revise_session(con, now, prior, kind, origin, status, [reason], price=row["price"], until=run["expires_at"])
    for reading in readings.values():
        reading.pop("intraday_signals", None)
    for s in _current(con, day, include_changes=True).values():
        if s["batch_id"] == run["batch_id"] and s["entity_id"] in readings and "close" in s["origin"]:
            readings[s["entity_id"]].setdefault("intraday_signals", []).append(_summary(s, now))
