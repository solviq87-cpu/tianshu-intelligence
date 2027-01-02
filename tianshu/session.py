"""Pure projection of one frozen intraday evidence set. No network or orders."""

from functools import lru_cache
from typing import NamedTuple
from datetime import datetime, time, timedelta
from decimal import Decimal
from hashlib import sha256
from itertools import groupby
import re

from contracts.daily_eligibility import DailyFacts, SnapshotKey, risk_reasons, warning_name
from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import CHINA, OBSERVATION_ONLY_FEEDS, _price, _source_id
from .facts import _canonical, _check, _fingerprint, _scheduled_closure, _simulated_source, _text, _utc
from .market import _change, _percent, trade_detail, comparable, opening_result
from .session_proof import corroborate, evidence_cap, market_minutes, validate_policy

RISK_STOP_REASONS = frozenset(("市场硬风险", "板块硬风险", "公告硬风险", "个股风险分达到85",
                               "既有硬风险缺后续实报与更新依据"))

# Ordinary Shanghai / Shenzhen A shares only. The dated calendar must
# independently confirm an ordinary session and the phase at the cutoff.
_PHASES = (
    (time(9, 15), "开盘竞价可撤单"), (time(9, 20), "开盘竞价不可撤单"),
    (time(9, 25), "开盘撮合"), (time(9, 30), "上午连续竞价"),
    (time(11, 30, 0, 1), "午休"), (time(13), "下午连续竞价"),
    (time(14, 57), "收盘集合竞价"), (time(15), "收盘及盘后"),
)
_ALLOWED = {"indicative": {"开盘竞价可撤单", "开盘竞价不可撤单", "收盘集合竞价"},
            "matched": {"开盘撮合"}, "trade": {"上午连续竞价", "下午连续竞价"},
            "close": {"收盘及盘后"}}
_EVENTS = {"move", "focus_in", "focus_out"}
_LANES = ("event", "focus", "market")

MOMENTUM_FIELDS = ("captured_at", "board", "max_items", "quotes", "sectors", "scan_seals", "stages", "candidates")
_SCREEN_COMMON = {"trade_date", "batch_id", "entity_id", "upstream", "evidence_ref", "known_at",
                  "mode", "kind", "captured_at", "valid_until", "universe_count", "observed_count"}
_SCREEN_FIELDS = {"opening": {"opening", "prior_seals"}, "momentum": set(MOMENTUM_FIELDS),
                  "preseal": {"start", "quotes"}}


@lru_cache(maxsize=512)
def market_phase(at):
    _check(at.utcoffset() is not None, "交易时钟须有时区")
    clock = at.astimezone(CHINA).time()
    return next((label for start, label in reversed(_PHASES) if clock >= start), "盘前")


def phase_end(at):
    local = at.astimezone(CHINA)
    return next(datetime.combine(local.date(), start, CHINA) for start, _ in _PHASES if local.time() < start)


_MILLISECOND = timedelta(milliseconds=1)


def _millis(delta):
    return delta // _MILLISECOND


def _natural(n):
    return type(n) is int and 0 <= n < 2**53


@lru_cache(maxsize=128)
def _valid_label(name, mode):
    return (_text(name) and all(c.isalnum() or c in " ._-()（）·" for c in name)
            and _simulated_source(name) == (mode == "synthetic")
            and (mode != "intraday" or _source_id(name) not in OBSERVATION_ONLY_FEEDS))


def _source(name, sources, mode):
    _check(isinstance(name, str) and name in sources,
           "来源不在授权内或含请求信息")
    _check(_valid_label(name, mode), "行情来源未核准用于当前用途")


def validate_screen(snapshot, sources, cutoff):
    packet = snapshot["screen"]
    validate_observation(packet)
    p = packet["payload"]
    _check(packet["quality"] == "available" and packet["entity_id"] == "CN:market:A"
           and p["kind"] in _SCREEN_FIELDS and p.keys() - {"confirmation"} == _SCREEN_COMMON | _SCREEN_FIELDS[p["kind"]]
           and p["entity_id"] == packet["entity_id"] and _text(p["evidence_ref"])
           and all(p[k] == snapshot[k] for k in ("mode", "trade_date", "batch_id")),
           "盘中筛选原件须同用途、同日同批，不能含收盘或其他字段")
    for origin in (packet["source"], p["upstream"]):
        _source(origin, sources, p["mode"])
    at, known, end = (parse_timestamp(p[k]) for k in ("captured_at", "known_at", "valid_until"))
    _check(at == parse_timestamp(packet["source_time"]) and at.astimezone(CHINA).date().isoformat() == p["trade_date"]
           and parse_timestamp(packet["received_time"]) <= known <= cutoff and known < end,
           "盘中筛选源、实收、知悉或有效时点不符")
    if p["kind"] == "opening":
        _check(market_phase(at) == "开盘撮合", "指示价和连续竞价不能替代开盘撮合")
    elif p["kind"] == "preseal":
        _check(market_phase(at) in _ALLOWED["trade"] and p["start"] in ("cold-continuous", "continue"),
               "封板前哨须在连续竞价阶段从有证初态或本机前一帧接续")
    else:
        size = p["max_items"]
        _check(_natural(size), "数量和连板数须为非负整数")
        _check(market_phase(at) in ("上午连续竞价", "下午连续竞价")
               and p["board"] in ("all", "main", "gem") and 0 < size <= 50,
               "动量筛选时段、板块或名次数量不符")


def _scope(snapshot, permit, now, cache=None):
    mode, day, batch = (snapshot[k] for k in ("mode", "trade_date", "batch_id"))
    cutoff = parse_timestamp(snapshot["as_of"])
    local = cutoff.astimezone(CHINA)
    _check(mode in ("historical", "synthetic", "intraday") and _text(batch)
           and now.utcoffset() is not None and cutoff <= now
           and local.date().isoformat() == day and not _scheduled_closure(local.date()),
           "用途、交易日或批次时刻不符")
    if mode == "intraday":
        _check(local.date() == now.astimezone(CHINA).date(), "跨日仅允许获准历史回放")
    _check(set(permit) - {"clock_policy", "market_roster", "signal_policy", "overseas"} == {"mode", "trade_date", "batch_id", "sources", "evidence_ref",
                           "local_analysis_and_archive", "valid_until", "calendar", "master"}
           and (permit["mode"], permit["trade_date"], permit["batch_id"]) == (mode, day, batch)
           and (mode == "synthetic" or permit["local_analysis_and_archive"] is True)
           and _text(permit["evidence_ref"]) and parse_timestamp(permit["valid_until"]) > now
           and isinstance(permit["sources"], list), "缺少本批有效的本地分析与留档许可")
    sources = set(permit["sources"])
    calendar, master = permit["calendar"], permit["master"]
    metadata = {"source", "trade_date", "known_at"}
    _check(set(calendar) == metadata | {"is_open", "ordinary_session", "phase", "rules_version", "session_close"}
           and set(master) - {"upstream"} == metadata | {"securities"}, "交易日历或名册含未核验字段")
    for record in (calendar, master):
        _source(record["source"], sources, mode)
        _check(record["trade_date"] == day and parse_timestamp(record["known_at"]) <= cutoff,
               "日历或名册不是该日当时已知记录")
    _check(calendar["is_open"] is True and calendar["ordinary_session"] is True
           and calendar["phase"] == market_phase(cutoff) and _text(calendar["rules_version"])
           and all(c.isalnum() or c in " ._-" for c in calendar["rules_version"])
           and parse_timestamp(calendar["session_close"]) == datetime.combine(local.date(), time(15), CHINA),
           "日历未确认普通交易时段、版本或实际阶段")
    if "upstream" in master:
        _source(master["upstream"], sources, mode)
    stocks = master["securities"]
    _check(isinstance(stocks, dict) and stocks, "缺少当日证券范围")
    if cache is None or cache.stocks is not stocks:
        _validate_stocks(stocks, mode)
        if cache is not None:
            cache.stocks = stocks
    if "signal_policy" in permit:
        validate_policy(permit, cutoff, _source)
    return mode, day, batch, cutoff, sources, stocks


def _validate_stocks(stocks, mode):
    for entity, stock in stocks.items():
        _check(re.fullmatch(r"(?:SH:stock:(?:60|68)|SZ:stock:(?:00|30))[0-9]{4}", entity)
               and set(stock) <= {"name", "sector", "trade_status", "is_st", "tradable", "reference_close_cny",
                                  "limit_up_cny", "limit_down_cny", "position"}
               and _text(stock["name"]) and _text(stock["sector"])
               and stock["trade_status"] in ("active", "suspended", "halted")
               and type(stock["tradable"]) is bool and type(stock["is_st"]) is bool,
               "证券范围或名册交易状态不符")
        _check(mode == "synthetic" or "position" not in stock, "行情名册不得代替本人持仓申报")
        prior = _price(stock["reference_close_cny"])
        if "limit_up_cny" in stock:
            _check(_price(stock["limit_up_cny"]) >= prior, "涨停价与当日前收冲突")
        if "limit_down_cny" in stock:
            _check(_price(stock["limit_down_cny"]) <= prior, "跌停价与当日前收冲突")


def _board(board, at, price, limit, kind):
    _check(isinstance(board, dict) and limit is not None and kind in ("trade", "close")
           and set(board) == {"first_at", "last_at", "breaks", "sealed", "seal_shares", "previous_streak",
                              "sector_streak", "amount_cny"}, "封板记录缺少当日涨停价或完整证据")
    first, last = (parse_timestamp(board[k]) for k in ("first_at", "last_at"))
    day = at.astimezone(CHINA).date()
    for stamp in (first, last):
        _check(stamp.astimezone(CHINA).date() == day and market_phase(stamp) in
               {"开盘撮合", "上午连续竞价", "下午连续竞价", "收盘及盘后"}
               and stamp <= datetime.combine(day, time(15), CHINA), "封板时刻不在交易窗口")
    sealed = board["sealed"]
    _check(first <= last <= at and type(sealed) is bool
           and all(_natural(board[k]) for k in ("breaks", "seal_shares", "previous_streak", "sector_streak"))
           and (sealed == (board["seal_shares"] > 0))
           and (not sealed or price == limit)
           and (board["breaks"] > 0 or (first == last and sealed)),
           "封板、开板、封单或涨停证据矛盾")
    closed = sealed and kind == "close"
    result = dict(board, touched=True, confirmed_close=closed, amount_cny=str(_price(board["amount_cny"])))
    if closed:
        result["streak"] = board["previous_streak"] + 1
        _check(result["streak"] <= board["sector_streak"], "板块梯队低于已确认连板数")
    return result


def _reading(packet, stock, day, batch, mode, sources, cutoff, *, digest=None):
    validate_observation(packet)
    _source(packet["source"], sources, mode)
    receipt = parse_timestamp(packet["received_time"])
    _check(receipt <= cutoff and receipt.astimezone(CHINA).date().isoformat() == day,
           "批次不能使用未来或其他交易日的回包")
    p = packet["payload"]
    if p is None:
        return None
    at = parse_timestamp(packet["source_time"])
    _source(p["upstream"], sources, mode)
    _check(p["entity_id"] == packet["entity_id"] and p["trade_date"] == day and p["batch_id"] == batch
           and _text(p["evidence_ref"]) and at.astimezone(CHINA).date().isoformat() == day
           and p["phase"] == market_phase(at), "证券、日期、阶段或批次绑定错误")
    end = parse_timestamp(p["valid_until"])
    _check(end > at, "记录时效无效")
    kind = p["kind"]
    common = {"entity_id", "trade_date", "batch_id", "upstream", "evidence_ref",
              "valid_until", "phase", "kind"}
    info = {k: packet[k] for k in ("source", "source_time", "received_time")}
    info["valid_until"] = p["valid_until"]
    info["observation_id"] = digest or _fingerprint(packet)
    if kind in _EVENTS:
        _check(set(p) == common | {"reason"} and _text(p["reason"]), "异动或重点变更缺少原始依据")
        info.update(reason=p["reason"], kind=kind)
    else:
        _check(kind in _ALLOWED and p["phase"] in _ALLOWED[kind]
               and set(p) <= common | {"reference_close_cny", "price_cny_unadjusted", "board", "trade_detail"},
               "价格类型与所处交易阶段不符")
        prior = _price(p["reference_close_cny"])
        price = _price(p["price_cny_unadjusted"])
        limit = stock.get("limit_up_cny")
        _check(prior == stock["reference_close_cny"] and (limit is None or price <= limit)
               and price >= stock.get("limit_down_cny", 0), "行情与当日适用前收或限价冲突")
        info["price"] = str(price)
        if "trade_detail" in p:
            _check(kind == "trade", "累计成交只适用于连续竞价")
            info["trade_detail"], info["detail_conflict"] = trade_detail(p["trade_detail"], price, stock)
            info["identity_conflict"] = info["trade_detail"]["name"] not in (None, "", stock["name"])
        if "board" in p:
            info["relay"] = _board(p["board"], at, price, limit, kind)
        elif limit is not None and price == limit and kind != "indicative":
            info["relay"] = {"touched": True, "confirmed_close": False}
    return at, receipt, kind, packet["quality"], end, info


def _different(left, right):
    return (left[5].get("identity_conflict") or right[5].get("identity_conflict")
            or left[5].get("detail_conflict") or right[5].get("detail_conflict")
            or left[2] != right[2] or Decimal(left[5]["price"]) != Decimal(right[5]["price"])
            or left[5].get("relay") != right[5].get("relay")
            or not comparable(left[5].get("trade_detail"), right[5].get("trade_detail")))


def _timeline(readings, current):
    """Order by source time, never by arrival; quarantine same-time contradictions."""
    events, prices = [], []
    previous = {}
    for moment, group in groupby(sorted(readings, key=lambda r: (r[0], r[1], r[5]["source"], r[5]["observation_id"])),
                                 key=lambda r: r[0]):
        values, changes = [], {}
        for item in group:
            at, receipt, kind, quality, end, info = item
            if kind in _EVENTS:
                if quality == "available":
                    changes.setdefault((kind, info["reason"]), dict(info, active=current < end))
            else:
                values.append(item)
        kinds = {k for k, _ in changes}
        _check(not {"focus_in", "focus_out"} <= kinds, "同一时刻重点加入和退出冲突")
        events.extend(changes.values())
        if values:
            first = values[0]
            conflict = (any(v[5].get("identity_conflict") or v[5].get("detail_conflict") for v in values)
                        or any(_different(v, first) for v in values[1:]))
            # Identical retransmission does not restart the freshness clock.
            preferred = next((v for v in values if v[3] == "available"), first)
            if preferred[2] == "trade":
                details = tuple(v[5]["trade_detail"] for v in values if "trade_detail" in v[5])
                # A bare retransmission may be first. All disclosed facts at
                # that instant still constrain both each other and the scan.
                earlier = tuple({id(v): v for v in previous.values()}.values())
                if details or earlier:
                    conflict = conflict or any(
                        not comparable(old, item) for i, item in enumerate(details) for old in details[:i]
                    ) or any(not comparable(old, item, later=True) for old in earlier for item in details)
                    preferred = (*preferred[:5], dict(preferred[5], checks=(details, earlier)))
                    if not conflict:
                        for detail in details:
                            for key in ("volume", "open_cny", "low_cny", "high_cny", "turnover_pct"):
                                if key in detail:
                                    previous[key] = detail
            prices.append((preferred, conflict))
    return events, prices


def _auction(prices, prior):
    auction = {}
    for (at, _, kind, quality, _, info), conflict in prices:
        if (kind not in ("indicative", "matched") or quality != "available"
                or at.astimezone(CHINA).time() >= time(9, 30)):
            continue
        if conflict:
            auction.pop(kind, None)
            continue
        if kind == "matched":
            _check(kind not in auction or Decimal(info["price"]) == Decimal(auction[kind]["price"]),
                   "同日实际开盘撮合价冲突")
        auction[kind] = dict(info)
    if "matched" in auction:
        auction.update(opening_result(auction["matched"]["price"], prior))
    return auction


def _position(stock):
    pos = stock.get("position")
    if pos is None:
        return None
    _check(set(pos) == {"held", "bought_today", "sellable", "settlement"}
           and pos["settlement"] == "T+1" and all(_natural(pos[k]) for k in ("held", "bought_today", "sellable"))
           and pos["sellable"] + pos["bought_today"] <= pos["held"],
           "T+1 持仓与可卖数量冲突")
    if pos["sellable"] == 0:
        return "T+1 可卖数量为零"
    if pos["bought_today"]:
        return "当日买入部分不可卖"
    return "可卖数量已核对，成交能力未确认"


def _focus_history(prices, events, focus):
    """Measure only receipts within a continuous, evidenced focus interval."""
    if not focus and not events:
        return []
    changes = iter(e for e in sorted(events, key=lambda e: parse_timestamp(e["received_time"]))
                   if e["kind"] in ("focus_in", "focus_out"))
    change = next(changes, None)
    end = previous = last_source = None
    intervals = []
    receipts = sorted(r[1] for r, conflict in prices if not conflict and r[3] == "available")
    for receipt in receipts:
        while change and parse_timestamp(change["received_time"]) <= receipt:
            source = parse_timestamp(change["source_time"])
            # A late, older addition must not reopen an already closed interval.
            if last_source is None or source > last_source:
                last_source = source
                focus = change["kind"] == "focus_in"
                end = parse_timestamp(change["valid_until"])
                previous = None
            change = next(changes, None)
        if focus and (end is None or receipt < end):
            if previous is not None and market_phase(previous) == market_phase(receipt):
                intervals.append(_millis(receipt - previous))
            previous = receipt
    return intervals


def _guard_prices(row, prices, history, current):
    """Keep each receipt in its own batch. A newer one may be shown separately."""
    if not history:
        return
    peers, newest = history["quotes"], history["latest"]
    reasons = row["reasons"]
    matched = row["auction"].get("matched")
    bad_open = matched and history["opening"] - {Decimal(matched["price"])}
    if history["conflict"]:
        row["auction"] = {}
    elif bad_open:
        for key in ("matched", "gap_pct", "low_open"):
            row["auction"].pop(key, None)
        reasons.append("跨批开盘撮合价冲突")
    status = "冲突"
    if history["conflict"]:
        reasons.append("跨批名册冲突，需更新证券或交易状态依据")
    elif not prices or not newest:
        return
    elif bad_open and prices[-1][0][2] == "matched":
        reasons.append("本批开盘价不能采用")
    elif prices[-1][0][0] > newest:
        return
    elif history["blocked"] or any(current >= until for _, until, _ in peers):
        status = "过期"
        reasons.append("同刻或更新批次的许可已过期，待新报价")
    else:
        current_tick = prices[-1][0]
        tick = min((item[0] for item in peers), key=lambda item: (item[1], item[5]["observation_id"]))
        details, earlier = row.get("trade_detail", ((), ()))
        disclosed = tuple(v[5]["trade_detail"] for v, _, _ in peers if "trade_detail" in v[5])
        if (any(_different(old, tick) or not aligned for old, _, aligned in peers)
                or any(not comparable(a, b) for i, a in enumerate(disclosed) for b in disclosed[:i])
                or newest == current_tick[0] and (_different(current_tick, tick)
                   or any(not comparable(a, b) for a in disclosed for b in details))):
            reasons.append("跨批同一源时刻的报价、口径或封板证据冲突")
        elif any(current >= old[4] or old[3] != "available" for old, _, _ in peers):
            status = "过期"
            reasons.append("已有同刻或更新的回包，不能用旧价或重传延长有效期")
        elif current_tick[0] == newest:
            if disclosed:
                # These are vetoes only. Never copy another batch's price,
                # source time or identity into the active batch.
                row["trade_detail"] = details + disclosed, earlier
            return
        else:
            status = "过期"
            reasons.append("本批报价迟到，未覆盖源时刻更新的原件")
            if row["status"] == "观察" and market_phase(newest) == market_phase(current):
                row["previous_quote"] = {k: tick[5][k] for k in ("source", "price", "source_time", "received_time")}
    if row["status"] not in ("暂停", "风险拦截"):
        row["status"] = status
    row.update(price=None, fresh=False, relay={})
    row.pop("trade_detail", None)


@lru_cache(maxsize=8192)
def _trade_percent(price, prior):
    return _percent(_change(price, prior))


def _row(entity, stock, readings, current, focus, suspected, history, timelines=None):
    prior = stock["reference_close_cny"]
    # Sorting and reconciling an unchanged sequence is independent of wall time.
    # Event activation, quote validity and the live risk decision are not.
    if timelines is not None and readings:
        previous = timelines.get(entity)
        if previous and readings is previous[0]:
            events, prices = [], previous[1]
        else:
            events, prices = _timeline(readings, current)
            if not events:
                timelines[entity] = readings, prices
    else:
        events, prices = _timeline(readings, current)
    intervals = _focus_history(prices, events, focus)
    for event in events:
        if event["kind"] in ("focus_in", "focus_out"):
            focus = event["kind"] == "focus_in" and event["active"]
    active_event = any(e["kind"] == "move" and e["active"] for e in events)
    reasons = []
    paused = stock["trade_status"] != "active" or not stock["tradable"]
    if paused:
        reasons.append("停牌、临停或不可交易")
    warning = stock["is_st"] or warning_name(entity, stock["name"]) or stock["name"].strip().endswith("退")
    if warning:
        reasons.append("风险警示或退市整理")
    position = _position(stock)
    if position:
        reasons.append(position)
    row = dict(entity_id=entity, name=stock["name"], sector=stock["sector"], prior=str(prior),
               price=None, source=None, source_time=None, received_time=None, age_ms=None, fresh=False,
               status="缺失", reasons=reasons, events=events, focus=focus, suspected=suspected and not active_event,
               auction=_auction(prices, prior), relay={}, formal=False)
    if prices:
        (at, receipt, kind, quality, end, info), conflict = prices[-1]
        age = current - at
        row.update(kind=kind, source=info["source"], observation_id=info["observation_id"],
                   source_time=info["source_time"],
                   received_time=info["received_time"], age_ms=_millis(age), valid_until=info["valid_until"])
        if conflict:
            row["status"] = "冲突"
            reasons.append("原报名称与当日名册冲突" if info.get("identity_conflict")
                           else info.get("detail_conflict") or "实收量价或封板证据冲突")
        elif quality != "available" or current >= end:
            row["status"] = "过期"
            reasons.append("报价已过期")
        elif market_phase(at) != market_phase(current):
            row["status"] = "阶段不符"
            reasons.append("当前交易阶段没有有效报价")
        elif not paused:
            row.update(price=info["price"], status="观察", relay=dict(info.get("relay", {})))
            if "checks" in info:
                row["trade_detail"] = info["checks"]
            row["fresh"] = age <= timedelta(seconds=15) and kind != "indicative"
            if kind == "indicative":
                reasons.append("指示价仅供观察，未证明实际撮合")
            if age > timedelta(seconds=15):
                reasons.append("源端超过 15 秒，仅供基础观察")
            if stock.get("limit_down_cny") == Decimal(info["price"]):
                reasons.append("跌停，成交能力未确认")
            if row["relay"].get("touched"):
                reasons.append("涨停触及不代表可成交")
    else:
        reasons.append("无有效价格记录")
    if paused:
        row["status"] = "暂停"
    elif warning:
        row["status"] = "风险拦截"
        row["fresh"] = False
    _guard_prices(row, prices, history, current)
    # Use the same unadjusted reference and rounding as the daily workbench.
    # Indicative auction prices are not executed changes.
    row["pct"] = (_trade_percent(row["price"], prior) if row["price"] is not None
                  and row["kind"] != "indicative" else None)
    if row["auction"].get("low_open"):
        reasons.append("实际撮合低于当日适用前收")
    if row["suspected"]:
        reasons.append("疑似异动，缺少有效原始事件")
    if intervals:
        row["intervals_ms"] = intervals
    return row


def _focus_exited(row):
    """An exit stays recorded for this tape until superseded, even after its event expires."""
    # _timeline has already sorted and checked the current batch by source time.
    return next((e["kind"] == "focus_out" for e in reversed(row["events"])
                 if e["kind"] in ("focus_in", "focus_out")), False)


def _active_move(row, now=None):
    # A long preceding batch can outlive the event seen by the planner.
    return any(e["kind"] == "move" and e["active"]
               and (now is None or e.get("valid_until") and now < parse_timestamp(e["valid_until"]))
               for e in row["events"])


def _already_tracked(row, now=None):
    return row["focus"] or row.get("priority") or _active_move(row, now)


def _priority(row, now=None):
    # A request for more evidence has no pool or signal authority.
    watch = row.get("level_watch")
    return _already_tracked(row, now) or bool(watch and not row.get("event_hold") and
                                              (now is None or now < parse_timestamp(watch["expires_at"])))


def _focus_seconds(row, policy, now, checked=None):
    """One interval per stock for planning, the sweep boundary and independent gap filling."""
    normal = policy["focus_seconds"]
    fast = policy.get("priority_seconds")
    tracked = _already_tracked(row, now)
    if fast and tracked and (market_phase(now) in _ALLOWED["indicative"] or _active_move(row, now)):
        return fast
    watch = row.get("level_watch")
    if (watch and not row.get("event_hold") and now < parse_timestamp(watch["expires_at"])
            and (not checked or parse_timestamp(checked) < parse_timestamp(row["source_time"]))):
        return fast or normal
    return normal if tracked else None


def _retry_delay(failure):
    # Attempts and grants are scoped to this trade date. Longer waits are
    # equivalent within a day and must not materialize an unbounded power.
    delay = failure["base_seconds"] * 2**min(17, failure["consecutive"] - 1)
    return timedelta(seconds=min(86400, delay))


def _focus_due(row, now, seconds, failure=None, move_check=None):
    """An expired price and a failed request both consumed a real slot."""
    last = parse_timestamp(row["received_time"]) if row["received_time"] else None
    if move_check:
        attempted = parse_timestamp(move_check)
        last = max(last, attempted) if last else attempted
    due = now
    if failure:
        at = parse_timestamp(failure["at"])
        last = max(last, at) if last else at
        due = max(due, at + _retry_delay(failure))
    if last and market_phase(last) == market_phase(now):
        due = max(due, last + timedelta(seconds=seconds))
    return due


def _watch_levels(snapshot, permit, rows, groups, market, current):
    """Use only the original stock's approved levels and exact continuous trade."""
    policy = permit.get("signal_policy")
    if (not policy or permit["mode"] != "intraday"
            or not (snapshot.get("refresh") or {}).get("limits", {}).get("focus")
            or market_phase(current) not in _ALLOWED["trade"]
            or not market or not market["valid"] or market["absent"] or market["outside"]):
        return
    known = max(parse_timestamp(v["known_at"]) for v in
                (policy, permit["master"], permit["market_roster"], permit["calendar"]))
    until = min(parse_timestamp(policy["valid_until"]), phase_end(current))
    if current >= until:
        return
    levels = policy["levels"]
    # A publication replaces a local follow-up only for its own rule.
    # Missing fields on another screen cannot erase the observed trade.
    # The shared risk overlay and one-attempt ledger still apply by stock.
    published = snapshot.get("screen", {}).get("payload", {}).get("kind")
    fast = snapshot["refresh"].get("priority_seconds")
    for row in rows:
        if (not row["timely"] or row["kind"] != "trade" or row["status"] != "观察" or row["reasons"]
                or (not fast and _already_tracked(row))
                or _focus_exited(row)):
            continue
        key = row["entity_id"]
        limits = [(kind, levels[kind][key]) for kind in ("momentum", "preseal")
                  if kind != published and key in levels.get(kind, {})]
        if not limits:
            continue
        at = parse_timestamp(row["source_time"])
        stock = permit["master"]["securities"][key]
        if at < known or not (stock.get("limit_up_cny") and stock.get("limit_down_cny")):
            continue
        # trade_detail on the public projection can include veto-only facts
        # from another batch. Only this receipt can prove a positive match.
        detail = next((r[5].get("trade_detail") for r in reversed(groups[key])
                       if r[5]["observation_id"] == row["observation_id"]), None)
        if not detail or detail["volume_unit"] != "share" or detail["amount_unit"] != "CNY":
            continue
        reached = [dict(kind=kind, price_cny=str(point["price_cny"]), minimum_shares=point["volume_shares"])
                   for kind, point in limits if Decimal(row["price"]) >= point["price_cny"]
                   and detail["volume"] >= point["volume_shares"]]
        if not reached:
            continue
        identity = SnapshotKey(key, at.astimezone(CHINA).date(), permit["batch_id"], row["observation_id"])
        facts = DailyFacts(identity, "available", "traded", stock["is_st"], stock["tradable"],
                           detail.get("turnover_pct"), detail["amount"], detail["amount_unit"], None, row["name"])
        hard, _ = risk_reasons(facts, None)
        end = min(until, at + timedelta(seconds=15, microseconds=1))
        end = evidence_cap(snapshot, permit, _utc(end), row)
        if not hard and current < end:
            row["level_watch"] = dict(levels=reached, volume_shares=detail["volume"], expires_at=_utc(end))
            if fast:
                row["level_watch"]["priority_seconds"] = fast


def _pending_move(row, received=None):
    """An unexpired price from before a move cannot confirm that move."""
    return any(e["kind"] == "move" and e["active"] and
               (not received or parse_timestamp(e["received_time"]) > received) and
               (not row["source_time"] or parse_timestamp(e["source_time"]) > parse_timestamp(row["source_time"]))
               for e in row["events"])


def _check_pacing(policy):
    minutes = market_minutes(policy)
    seconds = policy["focus_seconds"]
    _check(type(seconds) is int and 5 <= seconds < minutes * 60, "重点间隔须至少五秒且短于基础观察窗口")
    if "priority_seconds" in policy:
        fast = policy["priority_seconds"]
        _check(type(fast) is int and 10 <= fast <= 15 and fast < seconds,
               "优先补核间隔须为 10 至 15 秒且短于常规重点间隔")
    if "market_at" in policy:
        slots = policy["market_at"]
        _check("market_minutes" not in policy and isinstance(slots, list) and len(slots) in (2, 3)
               and all(isinstance(s, str) and re.fullmatch("[0-9]{2}:[0-5][0-9]", s)
                       and ("09:30" <= s < "11:30" or "13:00" <= s < "14:57") for s in slots)
               and slots == sorted(set(slots)), "限次轮转须按先后指定两个或三个连续竞价时刻，不与间隔轮询混用")


def _market_slot(policy, now):
    """Only the latest scheduled sweep in this continuous session may run."""
    local = now.astimezone(CHINA)
    for label in reversed(policy.get("market_at", ())):
        start = datetime.combine(local.date(), time.fromisoformat(label), CHINA)
        if start <= local and market_phase(start) == market_phase(now):
            return start
    return None


def _refresh(rows, policy, current, *, basic=None, timed=False, progress=None):
    """Plan only. No default request capacity, backoff or focus interval."""
    plan = dict(enabled=False, batches=[], waiting=[], backoff=[], cancelled=[], after={})
    if policy is None or market_phase(current) in ("盘前", "午休", "收盘及盘后"):
        return plan
    _check_pacing(policy)
    minutes = market_minutes(policy)
    window = timedelta(minutes=minutes)
    normal = timedelta(seconds=policy["focus_seconds"])
    fixed = "market_at" in policy
    slot = _market_slot(policy, current) if fixed else None
    sweep = (progress or {}).get("market_sweep", {})
    moves = (progress or {}).get("move_checks", {})
    bulk_only = sweep.get("bulk_only")
    if fixed:
        plan.update(market_at=policy["market_at"].copy(), focus_seconds=policy["focus_seconds"])
    if "priority_seconds" in policy:
        plan.update(focus_seconds=policy["focus_seconds"], priority_seconds=policy["priority_seconds"])
    if not slot or not sweep or sweep.get("at") != _utc(slot):
        sweep = {}
    primary = sweep.get("primary", {})
    backup = sweep.get("fallback", {})
    _check(set(policy) <= {"limits", "batch_size", "focus_seconds", "priority_seconds",
                           "market_minutes", "market_at", "after", "failures", "in_flight"}
           and set(policy["limits"]) == set(_LANES)
           and all(_natural(n) for n in policy["limits"].values())
           and _natural(policy["batch_size"]) and policy["batch_size"],
           "缺少分组预算、分批大小或重点刷新间隔")
    all_ids = {r["entity_id"] for r in rows}
    after = policy.get("after", {})
    _check(after.keys() <= set(_LANES) and set(after.values()) <= all_ids, "轮转位置不在本批范围")
    waiting = set()
    for entity, deadline in policy.get("in_flight", {}).items():
        _check(entity in all_ids, "在途证券不在本批范围")
        if parse_timestamp(deadline) <= current:
            plan["cancelled"].append(entity)
        else:
            waiting.add(entity)
    for entity, failure in policy.get("failures", {}).items():
        base, n = failure["base_seconds"], failure["consecutive"]
        at = parse_timestamp(failure["at"])
        _check(entity in all_ids and set(failure) == {"at", "base_seconds", "consecutive", "reason"}
               and _natural(base) and base > 0 and _natural(n) and n > 0
               and failure["reason"] in ("timeout", "rate_limit", "zero_fields", "conflict")
               and at <= current and at.astimezone(CHINA).date() == current.astimezone(CHINA).date(),
               "异常类别、退避参数或时点无效")
        if current - at < _retry_delay(failure):
            waiting.add(entity)
            plan["backoff"].append(dict(entity_id=entity, reason=failure["reason"], at=failure["at"]))
    # Expose eligibility, not a promise that a provider will accept a request.
    earliest = {}

    def consider(lane, at):
        if policy["limits"][lane] and at > current and market_phase(at) == market_phase(current):
            earliest[lane] = min(earliest.get(lane, at), at)

    if fixed:
        for label in policy["market_at"]:
            consider("market", datetime.combine(current.astimezone(CHINA).date(), time.fromisoformat(label), CHINA))
    queues = {lane: [] for lane in _LANES}
    supplemental, leaders = set(), set()
    attempted_levels = (progress or {}).get("level_checks", {})
    for row in rows:
        entity = row["entity_id"]
        if row["status"] == "暂停" or entity in waiting:
            continue
        age = row["age_ms"]
        local = (basic or {}).get(entity)
        received = parse_timestamp(local["received_time"]) if local else None
        checked = None if timed else received
        if moves.get(entity):
            attempted = parse_timestamp(moves[entity])
            checked = max(checked, attempted) if checked else attempted
        failure = policy.get("failures", {}).get(entity) if "priority_seconds" in policy else None
        if failure:
            # A move already present in an imported snapshot has no live
            # subscription cursor. Only a newer arrival may jump this wait.
            failed_at = parse_timestamp(failure["at"])
            checked = max(checked, failed_at) if checked else failed_at
        if not bulk_only and _pending_move(row, checked):
            queues["event"].append(entity)
        # A table without individual source times never gets the faster interval.
        cooling = not timed and received and current - received < normal
        seconds = None if bulk_only else _focus_seconds(row, policy, current, attempted_levels.get(entity))
        priority = seconds is not None
        if priority and (row.get("sector_watch") or row.get("trend_watch")):
            leaders.add(entity)
        if priority and row.get("level_watch") and not _already_tracked(row, current):
            supplemental.add(entity)
        receipt = parse_timestamp(row["received_time"]) if (fixed or priority) and row["received_time"] else None
        if priority:
            next_focus = _focus_due(row, current, seconds, failure,
                                    moves.get(entity) if "priority_seconds" in policy else None)
            consider("focus", max(next_focus, received + normal) if cooling else next_focus)
        if (priority and (fixed or entity in supplemental or "priority_seconds" in policy or seconds > 10)
                and current < _focus_due(row, current, seconds, failure,
                                         moves.get(entity) if "priority_seconds" in policy else None)):
            # A shorter validity period must blank the price, never quietly
            # accelerate a deliberately slower focus lane. Moves stay first.
            if policy["limits"]["focus"]:
                continue
            cooling = True
        if priority and not cooling and (row["price"] is None or (
                age >= 1000 * seconds and current - receipt >= timedelta(seconds=5))):
            # An old source clock cannot spend the next focus slot twice.
            # A genuinely new event still has its own priority above.
            queues["focus"].append(entity)
            if timed and policy["limits"]["focus"]:
                # A carry-over watch that gets no spare focus slot may still
                # receive its ordinary market display. Never replace a quote.
                if entity not in leaders or row["status"] != "缺失" or row.get("previous_quote"):
                    continue
        # With an explicitly slower sweep, an expired base print stays
        # unavailable until its slot. Events and focus keep their own budget.
        if fixed:
            if not slot or not policy["limits"]["market"] or (priority and cooling and policy["limits"]["focus"]):
                continue
            # A valid receipt may since have expired. It must disappear
            # from coverage without authorising another sweep via fallback.
            if (received and received >= slot) or (receipt and receipt >= slot
                    and receipt - parse_timestamp(row["source_time"]) < window):
                continue
            if primary.get(entity) or backup.get(entity) or (
                    (entity in primary or "*" in primary) and (not sweep.get("backup") or entity in backup)):
                continue
            queues["market"].append(entity)
            continue
        if not fixed:
            source = parse_timestamp(row["source_time"]) if row.get("source_time") else None
            if received or source:
                consider("market", max(x for x in (received, source) if x) + window)
        if received and current - received < window:
            continue
        if (age is None or age >= minutes * 60_000 or
                row["price"] is None and (minutes == 10 or row["status"] != "过期")):
            queues["market"].append(entity)
    chosen = set()
    plan["after"].update(after)
    for lane in _LANES:
        candidates = [e for e in queues[lane] if e not in chosen]
        cursor = after.get(lane)
        if cursor:
            candidates = [e for e in candidates if e > cursor] + [e for e in candidates if e <= cursor]
        if lane == "focus" and (supplemental or leaders):
            # Fill only the remaining slots. Keep each group's round-robin order.
            candidates.sort(key=lambda e: 2 if e in supplemental else int(e in leaders))
        selected = candidates[:policy["limits"][lane]]
        if timed and lane == "focus" and policy["limits"]["focus"]:
            # A time-free market receipt cannot settle a pending timed check.
            waiting.update(leaders.intersection(candidates[len(selected):]))
        size = policy["batch_size"]
        for i in range(0, len(selected), size):
            plan["batches"].append(dict(lane=lane, entities=selected[i:i + size]))
        if selected:
            plan["after"][lane] = selected[-1]
        chosen.update(selected)
    if earliest:
        plan["eligible_at"] = {lane: _utc(at) for lane, at in earliest.items() if not queues[lane]}
    plan["waiting"] = sorted(waiting | (set().union(*queues.values()) - chosen))
    return plan


class _Readings(NamedTuple):
    packets: list
    cutoff: datetime
    groups: dict
    seen: set
    delays: list
    failed: int
    providers: set


def _group(packets, stocks, day, batch, mode, sources, cutoff, cache):
    """Re-use only a privately held prefix of the identical, verified capture.

    Lists in a published index are immutable. A trial copies the individual
    groups that it affects, without changing the view of committed evidence.
    """
    _check(isinstance(packets, list), "盘中观测须为数组")
    base = cache.grouped if cache is not None else None
    if (base and base.cutoff <= cutoff and len(base.packets) <= len(packets)
            and (base.packets is packets or all(a is b for a, b in zip(base.packets, packets)))):
        if len(packets) == len(base.packets):
            if base.packets is not packets:
                cache.grouped = base._replace(packets=packets)
            return cache.grouped
        start, groups, seen = len(base.packets), base.groups.copy(), base.seen.copy()
        failed, delays, providers = base.failed, base.delays.copy(), base.providers.copy()
    else:
        base = None
        start, groups, seen = 0, {entity: [] for entity in stocks}, set()
        failed, delays, providers = 0, [], set()
    for i in range(start, len(packets)):
        packet = packets[i]
        entity = packet["entity_id"]
        _check(entity in stocks, "盘中证券不在名册")
        saved = cache.receipts.get(id(packet)) if cache is not None else None
        if saved is not None and saved[0] is packet:
            _, digest, reading, _ = saved
            _check(parse_timestamp(packet["received_time"]) <= cutoff, "禁止引用尚未到达的原件")
        else:
            raw = _canonical(packet)
            digest = sha256(raw.encode()).hexdigest()
            reading = _reading(packet, stocks[entity], day, batch, mode, sources, cutoff, digest=digest)
            if cache is not None:
                cache.receipts[id(packet)] = packet, digest, reading, raw
        if digest in seen:
            continue
        seen.add(digest)
        providers.add(packet["source"])
        if reading is None:
            failed += 1
        else:
            providers.add(packet["payload"]["upstream"])
            if base and groups[entity] is base.groups[entity]:
                groups[entity] = groups[entity].copy()
            groups[entity].append(reading)
            delays.append(_millis(reading[1] - reading[0]))
    delays.sort()
    index = _Readings(packets, cutoff, groups, seen, delays, failed, providers)
    if cache is not None:
        cache.grouped = index
    return index


def _trial(snapshot, permit, packets, current, history, cache):
    """Check changed securities before a batch commit. Never return a verdict.

    The caller has validated the current snapshot. The complete new snapshot
    still goes through _analyze, including all cross-source and clock checks.
    """
    stocks = permit["master"]["securities"]
    index = _group(snapshot["observations"] + packets, stocks, snapshot["trade_date"],
                   snapshot["batch_id"], snapshot["mode"], set(permit["sources"]), current, cache)
    focus, suspected = (set(snapshot.get(k, [])) for k in ("focus", "suspected"))
    invalid, conflict = set(), set()
    for e in {p["entity_id"] for p in packets}:
        try:
            row = _row(e, stocks[e], index.groups[e], current, e in focus, e in suspected,
                       history.get(e), cache.timelines)
        except ValueError:
            invalid.add(e)
        else:
            if row["status"] == "冲突":
                conflict.add(e)
    return invalid, conflict


def analyze_session(snapshot, permit, now, *, decision_time=None, history=None):
    return _analyze(snapshot, permit, now, decision_time=decision_time, history=history)


def _analyze(snapshot, permit, now, *, decision_time=None, history=None, cache=None):
    """Evaluate one complete, immutable local capture at its stated decision time.

    The caller supplies the authenticated clock, permission file and snapshot.
    Historical replays retain the original receipt times. The result is safe
    for local display, contains no raw files, and cannot create formal signals.
    """
    try:
        _check(set(snapshot) <= {"mode", "trade_date", "batch_id", "as_of", "observations",
                                 "focus", "suspected", "refresh", "clock_samples", "screen", "overseas"}, "盘中批次含未核验字段")
        mode, day, batch, cutoff, sources, stocks = _scope(snapshot, permit, now, cache)
        if "overseas" in snapshot or "overseas" in permit:
            from .morning_market import overseas_pairs
            overseas_pairs(snapshot, permit, _source)
        if "screen" in snapshot:
            validate_screen(snapshot, sources, cutoff)
        current = now if mode == "intraday" else cutoff
        if decision_time is not None:
            _check(cutoff <= decision_time <= now and decision_time.astimezone(CHINA).date().isoformat() == day,
                   "联动决策须在本交易日、原观测时点之后")
            current = decision_time
        focus, suspected = (snapshot.get(k, []) for k in ("focus", "suspected"))
        _check(isinstance(focus, list) and isinstance(suspected, list)
               and (set(focus) | set(suspected)) <= stocks.keys(), "重点或疑似异动证券不在当日名册")
        index = _group(snapshot["observations"], stocks, day, batch, mode, sources, cutoff, cache)
        focus, suspected = set(focus), set(suspected)
        history = history or {}
        timelines = cache.timelines if cache is not None else None
        rows = [_row(e, stocks[e], index.groups[e], current, e in focus, e in suspected, history.get(e), timelines)
                for e in sorted(stocks)]
        proof, market = corroborate(snapshot, permit, cutoff, current, rows, market_phase, _source, index.providers)
        _watch_levels(snapshot, permit, rows, index.groups, market, current)
        coverage = dict(total=len(rows), market=market,
                        timely=sum(r["timely"] for r in rows) if proof["valid"] else None, available=sum(r["price"] is not None for r in rows),
                        missing=sum(r["status"] == "缺失" for r in rows),
                        stale=sum(r["status"] == "过期" for r in rows),
                        paused=sum(r["status"] == "暂停" for r in rows),
                        phase_mismatch=sum(r["status"] == "阶段不符" for r in rows),
                        conflict=sum(r["status"] == "冲突" for r in rows),
                        focus=sum(r["focus"] for r in rows), fresh=sum(r["fresh"] for r in rows),
                        delays_ms=index.delays.copy(), failed=index.failed)
        return dict(mode=mode, trade_date=day, batch_id=batch, as_of=snapshot["as_of"],
                    phase=market_phase(current), rows=rows, coverage=coverage, formal=False, time_proof=proof,
                    rules_version=permit["calendar"]["rules_version"],
                    refresh=_refresh(rows, snapshot.get("refresh"), current))
    except (TypeError, KeyError, AttributeError, ArithmeticError, OverflowError, RecursionError) as exc:
        raise ValueError("盘中证据字段、时点或数值格式无效") from exc
