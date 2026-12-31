"""Advance the original warning rules one observation at a time, or audit a history.

V6_BO @ 9afcee50a5de318aa48b6bfa10e152120ec534f1
server.js 13190–13218, 16137–16185, 16386–16629, 28358–61, analysis.js 1475–1506.
"""

from collections import defaultdict, deque
from datetime import timedelta
from decimal import Decimal
from fractions import Fraction

from contracts.daily_eligibility import warning_name
from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _quote_number
from .auction import (AUCTION_FIELDS, _BOARD, _JUNK, _Missing, _need, _ordered, _prior_roles, _strong)
from .daily_patterns import _number, _positive
from .facts import _check, _fingerprint, _previous, _text
from .session import market_phase
from .wash import _rounded
from .pool_receipt import identities, market_receipt, missing, projection, sequence


PRESEAL_FIELDS = ("events",)
_NAME = "封板前哨"
_KINDS = {"auction": "竞价预判", "surge": "起涨", "rush": "冲板", "seal": "封板"}


def _timeline(run, packet, rows, events):
    day = run["trade_date"]
    start = parse_timestamp(day + "T09:15:00+08:00")
    opening = parse_timestamp(day + "T09:30:00+08:00")
    cutoff = min(parse_timestamp(packet["source_time"]), parse_timestamp(day + "T23:59:59.999999+08:00"))
    by_stock, seen = defaultdict(list), set()
    for event in events:
        _check(isinstance(event, dict) and event.keys() == {"entity_id", "kind", "at", "known_at"},
               "缺少原始预警身份或时点")
        key, kind = event["entity_id"], event["kind"]
        _check(isinstance(key, str) and key in rows and isinstance(kind, str) and kind in _KINDS,
               "预警类型或同批名册不符")
        at, known = (parse_timestamp(event[k]) for k in ("at", "known_at"))
        _check(start <= at <= known <= cutoff and (key, kind, at) not in seen,
               "预警重复或时点不符")
        seen.add((key, kind, at))
        if kind == "auction":
            _check(known <= opening, "开盘后才获知的记录不能用作竞价预判")
        elif kind in ("rush", "surge"):
            _check(market_phase(at) in ("上午连续竞价", "下午连续竞价"), "起涨或冲板不在连续竞价时段")
        if kind == "seal":
            _check(market_phase(at) in ("开盘撮合", "上午连续竞价", "下午连续竞价")
                   or at == parse_timestamp(day + "T15:00:00+08:00"), "封板不在有效成交时段")
            bar = rows[key].get("bar") or {}
            upper = _positive(bar.get("upper_limit"))
            if upper and bar.get("high") is not None:
                _check(_positive(bar["high"]) == upper, "封板记录与日内最高价冲突")
        by_stock[key].append((at, known, kind, event["at"]))
    return by_stock


def _momentum(history, quote):
    """Use only the prior cache. No part of today's final candle enters a trigger."""
    if len(history) < 25:
        raise _Missing("缺冲板判断所需的25根盘前日线")
    closes = [float(_positive(b["close"])) for b in history]
    highs = [float(_positive(b["high"])) for b in history]
    price = float(quote["price_cny"])
    ceiling = max(highs[-21:-1])
    low = min(closes[-20:])
    amplitude = (max(highs[-20:]) - low) / low * 100
    change = (closes[-1] - closes[-6]) / closes[-6] * 100
    return (25 <= amplitude <= 50 and 0 < change < 15 and price > sum(closes[-20:])/20*.99
            and 5 < (ceiling-price)/ceiling*100 < 18 and closes[-1] >= closes[-2] >= closes[-3]
            and quote["pct"] > 1.5)


def _opening(run, rows, sealed, auction, histories, session):
    if not session or not auction:
        raise _Missing("缺同批竞价原始撮合")
    data, _, closing = _need(market_receipt(run, auction, AUCTION_FIELDS), "缺同批竞价名册")
    _check(closing == sealed, "竞价与封板前哨收盘涨停名单冲突")
    live = {r["entity_id"]: r for r in session["rows"]}
    boards = {key for key in rows if _BOARD.fullmatch(key)}
    if not boards or not boards <= live.keys():
        raise _Missing("缺原主板、创业板开盘撮合")
    capture = parse_timestamp(data["captured_at"])
    _check(capture <= parse_timestamp(session["as_of"]), "竞价时点晚于当批采集")
    opening = _ordered(data["opening"], boards)
    prior = {}
    for key in rows:
        history = histories.get(key, ())
        if len(history) < 2 or history[-1]["trade_date"] != run["trade_date"]:
            raise _Missing("缺竞价相邻交易日")
        prior[key] = history[-2]
    roles = _prior_roles(data, rows, prior, capture, run.get("rotation_evidence") or {})
    strong = _strong(run["trade_date"], opening, live, capture, roles, closing=rows)
    known = data["captured_at"]
    if session.get("verified_preseal"):
        original = _need(session.get("frozen_opening"), "缺盘中前哨所接续的原开盘筛选")
        anchor = session["verified_preseal"][0]["opening"]
        _check(anchor and anchor["screen"] == _fingerprint(original)
               and original["captured_at"] == data["captured_at"]
               and list(strong) == [item["entity_id"] for item in original["entries"]],
               "前哨开盘原件或强势顺序与盘中留存不符")
        known = parse_timestamp(original["checked_at"]).astimezone(CHINA).isoformat()
    if not strong:
        return []
    secondary = []
    for item in opening:
        key = item["entity_id"]
        if key in strong or _JUNK.search(rows[key]["name"]) or warning_name(key, rows[key]["name"]):
            continue
        gain = _rounded((float(live[key]["auction"]["matched"]["price"]) - float(rows[key]["prior"]))
                        / float(rows[key]["prior"])*100, 2)
        if 1 <= gain <= 5 and item["amount_cny"] > 3000000:
            if _need(item["float_cap_cny"], "缺竞价次强流通市值") >= 4000000000:
                secondary.append(key)
    return [dict(entity_id=key, kind="auction", at=data["captured_at"], known_at=known)
            for key in [*secondary[:120], *strong]]


def _check_scan(shot, rows, live, last, *, closing):
    from .momentum import _quote
    items = _need(sequence(shot["quotes"]), "缺完整盘中快照")
    _check(all(isinstance(q, dict) for q in items), "盘中快照缺失")
    if identities([q["entity_id"] for q in items]) != rows.keys():
        raise _Missing("盘中快照名册未齐")
    capture = parse_timestamp(shot["captured_at"])
    extra = {"big_net_cny", "super_net_cny", "is_st", "tradable"}
    for q in items:
        key = q["entity_id"]
        row = rows[key]
        _check(extra <= q.keys() and "prior" not in q and type(q["tradable"]) is bool
               and type(q["is_st"]) is bool, "前哨需原始交易状态及大单净额")
        # Same 15-second quote/estimate contract. No EMA or previous ranking is consumed.
        _quote({k: v for k, v in q.items() if k not in extra} | {"prior": None}, row, capture, live.get(key))
        for k in ("big_net_cny", "super_net_cny"):
            amount = _number(_quote_number(_need(q[k], "缺大单原件")))
            _check(abs(amount) <= q["amount_cny"], "大单净额超出当日成交额")
        if closing:
            bar = row.get("bar") or {}
            if any(bar.get(k) is None for k in ("upper_limit", "limit_pct", "open", "high", "low", "volume")) or not row.get("amount"):
                raise _Missing("缺收盘价量及限幅核对原件")
            _check(q["upper_limit_cny"] == _positive(bar["upper_limit"]) and q["limit_pct"] == _positive(bar["limit_pct"])
                   and q["open_cny"] == _positive(bar["open"]) and q["high_cny"] <= _positive(bar["high"])
                   and q["low_cny"] >= _positive(bar["low"]) and q["volume_shares"] <= _positive(bar["volume"])
                   and q["amount_cny"] <= _positive(row["amount"]), "盘中记录与收盘价量冲突")
        elif (row.get("entity_id") != key or not row.get("source_time") or not row.get("received_time")
              or parse_timestamp(row["source_time"]) != parse_timestamp(q["source_time"])
              or parse_timestamp(row["received_time"]) != parse_timestamp(q["received_time"])):
            raise _Missing("前哨快照缺同股同刻的实报成交")
        if key in last:
            old = last[key]
            before, current = parse_timestamp(old["source_time"]), parse_timestamp(q["source_time"])
            _check(before <= current
                   and all(old[k] == q[k] for k in ("name", "sector", "reference_close_cny", "open_cny",
                                                     "upper_limit_cny", "limit_pct"))
                   and old["high_cny"] <= q["high_cny"] and old["low_cny"] >= q["low_cny"]
                   and old["amount_cny"] <= q["amount_cny"] and old["volume_shares"] <= q["volume_shares"]
                   and (before < current or (
                       parse_timestamp(old["received_time"]) == parse_timestamp(q["received_time"])
                       and all(old[k] == v for k, v in q.items() if k not in ("source_time", "received_time")))),
                   "前哨快照倒序或同刻冲突")
        last[key] = dict(q)
    return items


def _history(histories, key, capture, day, prior):
    bars = [b for b in histories.get(key, []) if b["trade_date"] < day][-25:]
    if len(bars) < 4:
        raise _Missing("缺相邻四日盘前连板核验")
    expected, following = _previous(day), _positive(prior)
    for b in reversed(bars):
        _check(b["trade_date"] == expected and b["entity_id"] == key and _positive(b["close"]) == following
               and b.get("price_basis", "unadjusted") == "unadjusted"
               and parse_timestamp(b["as_of"]) <= capture, "前哨历史跨股、含未来数据或不连续")
        expected, following = _previous(expected), _positive(b["prior"])
    return bars


def _segments(run, raw):
    """A continuation must carry the earlier observations, not a claimed cooldown."""
    _check(isinstance(raw, dict) and {"start", "scans"} <= raw.keys() <= {"start", "scans", "prior"},
           "前哨快照字段不符")
    shots = sequence(raw["scans"])
    if not shots:
        raise _Missing("缺连续竞价快照")
    start = raw["start"]
    if start == "continue":
        prior = _need(raw.get("prior"), "缺同日较早的前哨原件，不能重置冷却")
        scope = {"trade_date", "batch_id", "mode"}
        _check(isinstance(prior, dict) and prior.keys() == scope | {"start", "scans", "known_at", "evidence_ref"}
               and all(prior[k] == run[k] for k in scope) and _text(prior["evidence_ref"]),
               "前哨前段原件跨日、跨批、用途或凭据不符")
        earlier = sequence(prior["scans"])
        if not earlier:
            raise _Missing("缺完整前段快照，无法核对已触发和冷却状态")
        _check(parse_timestamp(earlier[-1]["captured_at"]) <= parse_timestamp(prior["known_at"])
               < parse_timestamp(shots[0]["captured_at"]), "前哨前段记录尚不可知或与本次重叠")
        start, shots = prior["start"], [*earlier, *shots]
    else:
        _check("prior" not in raw, "已有前态不能声明冷启动")
    if start not in ("cold-open", "cold-continuous"):
        raise _Missing("前哨缺冷启动证明或依赖已学习的推送强度及历史冷却状态")
    return start, shots


def _advance(day, shot, rows, histories, state, *, live, closing, prior):
    """Consume one scan. Only the latest quotes and rule memory survive a restart."""
    _check(isinstance(shot, dict) and shot.keys() == {"captured_at", "quotes"}, "前哨采集批次字段不符")
    stamp = shot["captured_at"]
    now = parse_timestamp(stamp)
    _check(now.astimezone(CHINA).date().isoformat() == day
           and market_phase(now) in ("上午连续竞价", "下午连续竞价"), "前哨快照跨日或非连续竞价")
    if state is None:
        last, previous, cool, vetoed = {}, set(), {}, {}
        entered, warned, rushed = set(), set(), set()
    else:
        fields = {"trade_date", "captured_at", "last", "boards", "cool", "vetoed", "entered", "warned", "rushed"}
        _check(isinstance(state, dict) and state.keys() == fields and state["trade_date"] == day
               and parse_timestamp(state["captured_at"]) < now and state["last"].keys() == rows.keys(),
               "前哨续算跨日、快照倒序或名册不符")
        last, previous, cool = state["last"].copy(), set(state["boards"]), state["cool"].copy()
        vetoed = {k: tuple(v) for k, v in state["vetoed"].items()}
        entered, warned, rushed = (set(state[k]) for k in ("entered", "warned", "rushed"))
    quotes = _check_scan(shot, rows, live, last, closing=closing)
    boards = {q["entity_id"]: q["seal_shares"]*_number(q["price_cny"]) for q in quotes if q["seal_shares"]}
    events = []

    def record(kind, key):
        events.append(dict(entity_id=key, kind=kind, at=stamp, known_at=stamp))

    def history(key):
        if key not in prior:
            prior[key] = _history(histories, key, now, day, rows[key]["prior"])
        return prior[key]

    # A risk change also matters in a scan with no sealed stocks.
    for q in quotes:
        key = q["entity_id"]
        if q["is_st"] or warning_name(key, q["name"]):
            vetoed.setdefault(key, (stamp, "风险警示或退市"))
        elif not q["tradable"]:
            vetoed.setdefault(key, (stamp, "不可交易"))
    if boards:
        if previous:
            fresh = [k for k in boards if k not in previous and k not in entered and boards[k] >= 50000000]
            for key in sorted(fresh, key=boards.get, reverse=True)[:3]:
                record("seal", key)
                entered.add(key)
        ready = []
        for q in quotes:
            key = q["entity_id"]
            if key in vetoed:
                continue
            # Once the first non-empty board has been processed, all non-vetoed
            # names have passed the same four-day check on this fixed roster.
            if not previous and all((_positive(b["close"])/_positive(b["prior"])-1)*100
                                    >= _number(q["limit_pct"])-Fraction(1, 2) for b in history(key)[-4:]):
                vetoed[key] = (stamp, "此前连续四日涨停")
                continue
            if key not in rushed and (key not in cool or now-parse_timestamp(cool[key]) >= timedelta(minutes=30)):
                ready.append(q)
        for q in ready:
            key = q["entity_id"]
            gap = _number(q["limit_pct"]) - _number(q["pct"])
            if Fraction(3, 10) < gap <= Fraction(5, 2) and q["main_net_cny"] > 0 and q["amount_cny"] > 100000000:
                # Only the historical bars are invariant. Price changes the distance to the high.
                if _momentum(history(key), q):
                    record("rush", key)
                    rushed.add(key)
                    cool[key] = stamp
        for q in ready:
            key = q["entity_id"]
            fast = q["speed_pct"] > 2
            flow = q["main_pct"] > Decimal(".3") or max(q[k] for k in ("main_net_cny", "big_net_cny", "super_net_cny")) > 0
            if (key not in warned and key not in rushed and q["float_cap_cny"] >= 4000000000
                    and 3 <= q["pct"] <= Decimal("6.5") and q["limit_pct"]-q["pct"] >= 3
                    and q["amount_cny"] >= 150000000 and q["speed_pct"] > 0 and (fast or flow)):
                record("surge", key)
                warned.add(key)
                cool[key] = stamp
        previous = set(boards)
    updated = dict(trade_date=day, captured_at=stamp, last=last, boards=sorted(previous),
                   cool=cool, vetoed={k: list(v) for k, v in vetoed.items()},
                   entered=sorted(entered), warned=sorted(warned), rushed=sorted(rushed))
    return events, vetoed, updated


def live_preseal(day, shot, rows, histories, previous):
    """Advance a proven cold start or the session store's private checkpoint.

    The caller binds each raw quote to the local observation and daily limit.
    No caller-supplied event list, closing bar or previous scan is replayed.
    """
    return _advance(day, shot, rows, histories, previous, live=rows, closing=False, prior={})


def _revocation(event, signal, veto):
    """Use the first unresolved exit after this trigger, not the closing receipt."""
    at, why = veto or (signal["known_at"], "、".join(signal["reasons"]))
    start, later = parse_timestamp(event["known_at"]), parse_timestamp(at)
    exit_step = None
    for step in reversed(signal.get("changes", ())):
        when = parse_timestamp(step["known_at"])
        if step["state"] == "有效" or when < start:
            break
        if step["state"] in ("已撤回", "风险撤回") and when < later:
            exit_step = step
    if exit_step is None:
        return at, why
    stamp = parse_timestamp(exit_step["known_at"]).astimezone(CHINA).isoformat()
    price = "" if exit_step.get("price") is None else f" · 记录价 {exit_step['price']} 元"
    return stamp, f"盘中信号{exit_step['state']}{price}。后续 {later.astimezone(CHINA).isoformat()} {why}"


def _alerts(run, raw, rows, sealed, histories, session, auction):
    start, shots = _segments(run, raw)
    verified = (session or {}).get("verified_preseal", ())
    if verified is None:
        raise _Missing("原盘中扫描时点或证据未齐，不能事后覆盖")
    if start == "cold-open":
        opening = _opening(run, rows, sealed, auction, histories, session)
    else:
        _check(auction is None, "同批已有竞价，不能忽略盘前采集")
        opening = []
    live = {r["entity_id"]: r for r in session["rows"]} if session else {}
    day = run["trade_date"]
    timeline, prior, state = deque(maxlen=20), {}, None
    seen, sectors, first_board = defaultdict(dict), set(), {}
    checked_quotes, vetoed, pending = {}, {}, {}
    # Preserve first detection independently of the original 20-event display.
    discovered = {}

    def review_decisions(record, at, scope):
        for key, reasons in record.get("veto", {}).items():
            if key in scope and reasons:
                vetoed.setdefault(key, (at, "、".join(reasons)))
        for entry in record["entries"]:
            key = entry["entity_id"]
            if key not in scope:
                continue
            decision = entry.get("decision", {})
            if decision.get("status") == "blocked":
                vetoed.setdefault(key, (at, "、".join(decision["reasons"])))
            elif decision.get("status") != "eligible":
                pending[key] = decision.get("reasons") or ["缺盘中即时确认依据"]

    for event in opening:
        key = event["entity_id"]
        original = live[key]["auction"]["matched"]
        discovered[key] = event, original["source_time"], str(original["price"])
    if opening and verified:
        # A later clearance can authorise a fresh signal, never an earlier
        # opening prediction which was blocked or still awaiting evidence.
        original = session["frozen_opening"]
        review_decisions(original, opening[0]["known_at"], discovered)
        for key in discovered.keys() - {entry["entity_id"] for entry in original["entries"]}:
            pending[key] = ["竞价次强仅供回顾，缺当时独立确认依据"]

    for index, shot in enumerate(shots):
        # A frozen frame already matched its original trade on arrival. At
        # close the display price may be blank because its phase has ended.
        if verified:
            record = verified[index]
            _check(record["at"] == shot["captured_at"], "本机前哨留档时点不符")
            _check_scan(shot, rows, {}, checked_quotes, closing=True)
            # The upstream scan may predate the actual local decision. Keep
            # both clocks and never backdate a hit or veto to the scan.
            checked = parse_timestamp(record["checked_at"]).astimezone(CHINA).isoformat()
            events = [dict(e, known_at=checked) for e in record["events"]]
            review_decisions(record, checked, rows)
        else:
            events, vetoed, state = _advance(day, shot, rows, histories, state, live=live, closing=True, prior=prior)
        now = parse_timestamp(shot["captured_at"])
        for event in events:
            timeline.appendleft(event)
            key = event["entity_id"]
            if event["kind"] != "seal" and key not in discovered:
                quote = checked_quotes[key] if verified else state["last"][key]
                discovered[key] = event, quote["source_time"], str(quote["price_cny"])
        # A sector event also occupies a slot in the original twenty-event log.
        for q in shot["quotes"]["items"]:
            if not q["seal_shares"]:
                continue
            key = q["entity_id"]
            first_board.setdefault(key, q["source_time"])
            sector = rows[key]["sector"]
            seen[sector].setdefault(key, now)
            if sector not in sectors and sum(now-t < timedelta(minutes=10) for t in seen[sector].values()) >= 3:
                sectors.add(sector)
                timeline.appendleft(None)
    lifecycle = []
    for key, (event, source_time, price) in discovered.items():
        if verified:
            for signal in live.get(key, {}).get("intraday_signals", []):
                if signal["phase"] != market_phase(parse_timestamp(event["at"])):
                    continue
                if signal["state"] in ("风险撤回", "已撤回", "收盘撤回", "收盘更正"):
                    vetoed[key] = _revocation(event, signal, vetoed.get(key))
                elif signal["state"] in ("收盘待核", "暂停待核"):
                    pending[key] = signal["reasons"]
                elif signal["state"] == "收盘确认":
                    pending.pop(key, None)
        if rows[key]["status"] == "blocked":
            # The closing verdict can revoke the warning now, never at an earlier quote.
            vetoed.setdefault(key, (run["as_of"], "收盘风险复核否决"))
        revoked, reason = vetoed.get(key, (None, None))
        lifecycle.append(dict(entity_id=key, signal_id=rows[key]["signal_id"], first_at=event["known_at"],
                              first_kind=event["kind"], first_source_time=source_time, first_price=price,
                              first_seal_at=first_board.get(key),
                              revoked_at=revoked, reason=reason))
    return opening + [e for e in timeline if e], vetoed, lifecycle, pending


def preseal_projection(run, packet, *, member, histories=None, session=None, auction=None):
    """These retrospective triggers never authorise or imply delivery."""
    if packet is None:
        return {}, {}
    extra, vetoed, observed, pending = {}, {}, {}, {}
    # session_for_run has already quarantined conflicting prices, limits
    # and totals. A confirmed first seal may predate a sampled re-seal.
    for reading in (session or {}).get("rows", ()):
        relay = reading.get("relay") or {}
        if reading.get("kind") == "close" and relay.get("confirmed_close") and relay.get("first_at"):
            observed[reading["entity_id"]] = parse_timestamp(relay["first_at"])
    if "snapshots" in (packet.get("payload") or {}):
        try:
            data, rows, sealed = _need(market_receipt(run, packet, ("snapshots",)), "缺完整原始前哨快照")
            events, vetoed, lifecycle, pending = _alerts(run, data["snapshots"], rows, sealed, histories or {}, session, auction)
            for record in lifecycle:
                key, stamp = record["entity_id"], record["first_seal_at"]
                sampled = parse_timestamp(stamp) if stamp else None
                closed = observed.get(key)
                if closed and (not sampled or closed < sampled):
                    record["first_seal_at"] = closed.astimezone(CHINA).isoformat()
                elif sampled:
                    observed[key] = sampled
            extra = dict(triggers=events, risk_veto=sorted(vetoed), lifecycle=lifecycle)
        except _Missing as exc:
            return missing(_NAME, run, str(exc))
    else:
        receipt = market_receipt(run, packet, PRESEAL_FIELDS)
        if receipt is None or (events := sequence(receipt[0]["events"])) is None:
            return missing(_NAME, run, "缺同日完整涨停池或原竞价与预警事件归档")
        _, rows, sealed = receipt
    timeline = _timeline(run, packet, rows, events)
    hits, results = 0, []
    for key, history in timeline.items():
        today = key in sealed
        visible = [e for e in history if e[2] != "auction" or today]
        if not visible:
            continue
        first = min((at for at, _, kind, _ in visible if kind == "seal"), default=None)
        # The original top-three seal log can omit an earlier actual seal.
        # A later re-seal must not turn a post-seal warning into early detection.
        # Closing evidence can rule out an early hit. It cannot supply
        # the missing original seal event for a surge or rush.
        boundary = min((t for t in (first, observed.get(key)) if t), default=None)
        before = any((kind == "auction" and (not boundary or known < boundary))
                     or kind in ("rush", "surge") and first and known < boundary
                     for _, known, kind, _ in visible)
        counted = today and before
        hits += counted
        reason = "收盘封板，计入提前预警" if counted else (
            "收盘封板，未证实提前预警" if today else "未收盘封板，不计入提前预警")
        events_at = [f"{stamp} {_KINDS[kind]}" + (
            f"，知悉于 {known.astimezone(CHINA).isoformat()}" if known > at else "")
            for at, known, kind, stamp in sorted(visible)]
        if key in observed:
            events_at.append(f"首次实报封板 {observed[key].astimezone(CHINA).isoformat()}")
        row = rows[key]
        if key in vetoed:
            at, why = vetoed[key]
            row = dict(row, status="blocked", reasons=[f"{at} {why}，前哨已失效", *row["reasons"]])
        elif key in pending and row["status"] == "eligible":
            row = dict(row, status="observe", reasons=list(pending[key]))
        results.append((row, [reason, *events_at]))
    ratio = f"提前预警 {hits}/{len(sealed)}" if sealed else "收盘封板为零，无可计算比例"
    if extra:
        label = "同批快照接续复算" if data["snapshots"]["start"] == "continue" else "冷启动快照复算"
        if (session or {}).get("verified_preseal"):
            label = "复用本机逐帧触发并核对收盘"
        ratio = f"{label}，仅回顾触发，未外发。" + ratio
    return projection(_NAME, results, member, f"{ratio}。列表包含未封板及仅记录封板的证券",
                      warned_count=hits, sealed_count=len(sealed), **extra)
