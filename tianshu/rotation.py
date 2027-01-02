"""Dated, descriptive market comparisons. Never assigns scores or eligibility."""

from collections import defaultdict
from datetime import date
from decimal import Context, Decimal, localcontext
from fractions import Fraction
import re
from statistics import median

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, normalized_id
from .facts import _previous
from .market import _change, _percent, _positive, _summary, basis_changed, limit_result, overview
from .pool_receipt import sector_roles


ROTATION_FIELDS = ("previous_trade_date", "index_roles", "memberships", "previous_streaks",
                   "flows", "etfs", "roles")


def _require(condition, reason="市场轮动的身份、成分、时点或原始依据不符"):
    if not condition:
        raise ValueError(reason)


def _fields(record, keys):
    _require(isinstance(record, dict) and record.keys() == set(keys.split()))


def _public(value):
    normalized_id(value)
    _require(not any(c in value for c in ("://", "?", "#", "@", "\\", "/")))
    return value


def _net(value):
    _require(type(value) in (int, Decimal) and Decimal(value).is_finite())
    _positive(Decimal(value).copy_abs(), zero=True)
    return str(value)


def rotation_evidence(payload, run):
    """Check the supplement after the pipeline binds the v0 source and permit.

    Only public fields are retained here. Source evidence stays in frozen_inputs.
    Membership is a snapshot effective by the close and known at the decision.
    """

    _require(isinstance(payload, dict) and payload.keys() == {
        "entity_id", "trade_date", "batch_id", "upstream", "evidence_ref", "known_at", *ROTATION_FIELDS})
    day = run["trade_date"]
    close = parse_timestamp(day + "T15:00:00+08:00")
    known = parse_timestamp(payload["known_at"])
    _require(payload["entity_id"] == "CN:market:A" and payload["trade_date"] == day
             and payload["batch_id"] == run["batch_id"] and close <= known <= parse_timestamp(run["as_of"]))
    previous = payload["previous_trade_date"]
    _require(previous is None or previous == _previous(day), "相邻交易日不连续，请核对日期与休市安排")
    context = run.get("context") or {}
    indexes = {i["name"] for i in context.get("indexes", [])}
    labels = payload["index_roles"]
    _require(isinstance(labels, dict) and labels.keys() <= {"trend", "small", "large"}
             and all(isinstance(v, str) and v in indexes for v in labels.values())
             and ("small" not in labels or labels["small"] != labels.get("large")))
    rows = {r["entity_id"]: r for r in run["rows"]}
    streaks = payload["previous_streaks"]
    _require(isinstance(streaks, dict) and streaks.keys() <= rows.keys() and (not streaks or previous)
             and all(type(n) is int and 0 <= n < 2**53-1 for n in streaks.values()))
    _require(all(isinstance(payload[k], list) for k in ("memberships", "roles", "flows", "etfs")))
    sections, names = {}, set()
    for group in payload["memberships"]:
        _fields(group, "kind name size members effective_at known_at mainline")
        kind, name = group["kind"], _public(group["name"])
        members, size = group["members"], group["size"]
        key = kind, normalized_id(name)
        _require(kind in ("industry", "concept") and key not in names and isinstance(members, list)
                 and all(isinstance(m, str) and m in rows for m in members)
                 and type(size) is int and 0 < len(members) == len(set(members)) <= size < 2**53
                 and parse_timestamp(group["effective_at"]) <= close
                 and parse_timestamp(group["known_at"]) <= known)
        if kind == "industry":
            _require(set(members) == {e for e, r in rows.items() if r["sector"] == name}
                     and context.get("sector_sizes", {}).get(name, size) == size)
        if group["mainline"] is not None:
            _fields(group["mainline"], "state basis")
            _require(group["mainline"]["state"] in ("active", "fading"))
            _public(group["mainline"]["basis"])
        sections[kind, name] = set(members)
        names.add(key)
    claims = set()
    for role in payload["roles"]:
        _fields(role, "kind name entity_id role basis")
        kind, name, entity = role["kind"], role["name"], role["entity_id"]
        _require(kind in ("industry", "concept") and isinstance(name, str) and isinstance(entity, str)
                 and entity in sections.get((kind, name), ()) and (kind, name, entity) not in claims
                 and role["role"] in ("龙头", "中军", "补涨", "跟风"))
        _public(role["basis"])
        claims.add((kind, name, entity))
    flows, etfs, seen = [], [], set()
    for flow in payload["flows"]:
        _fields(flow, "scope name net_cny estimated basis")
        scope, name = flow["scope"], _public(flow["name"])
        _require(isinstance(scope, str) and (scope, name) not in seen and type(flow["estimated"]) is bool
                 and ((scope, name) in sections or scope == "stock" and name in rows
                      or scope == "market" and name == "CN:market:A"))
        _public(flow["basis"])
        seen.add((scope, name))
        flows.append(flow | {"net_cny": _net(flow["net_cny"])})
    codes = set()
    for fund in payload["etfs"]:
        _fields(fund, "code name amount_cny net_cny estimated basis")
        code, amount, net = fund["code"], fund["amount_cny"], fund["net_cny"]
        _require(isinstance(code, str) and re.fullmatch("[0-9]{6}", code)
                 and code not in codes and type(fund["estimated"]) is bool
                 and (amount is not None or net is not None))
        _public(fund["name"])
        _public(fund["basis"])
        codes.add(code)
        etfs.append(fund | {"amount_cny": str(_positive(amount, zero=True)) if amount is not None else None,
                            "net_cny": _net(net) if net is not None else None})
    return dict(previous_trade_date=previous, index_roles=labels, memberships=payload["memberships"],
                previous_streaks=streaks, roles=payload["roles"], flows=flows, etfs=etfs,
                known_at=payload["known_at"])


def _delta(now, prior):
    return _percent(now - prior) if now is not None and prior is not None else None


def _ratio(now, prior):
    if now is None or prior is None or Fraction(prior) <= 0:
        return None
    return _percent(Fraction(now) / Fraction(prior) - 1)


def _totals(group, rows, complete):
    volumes = [r.get("bar", {}).get("volume") for r in rows]
    upper = complete and group["limit_count"] == len(rows)
    return dict(volume=str(sum(map(int, volumes))) if complete and all(volumes) else None,
                amount_cny=group["amount"] if complete else None,
                sealed=group["sealed"] if upper else None, opened=group["opened"] if upper else None,
                down_limit=group["down_limit"] if complete and group["lower_count"] == len(rows) else None)


def _ladder(day, evidence, prior, sealed):
    market, rows = day["market"], day["names"]
    market.update(height=None, ladder=[], promotion_pct=None)
    if sealed is None:
        return {}
    counts = {e: n for e, n in evidence.get("previous_streaks", {}).items() if e not in day["basis_gaps"]}
    previous = {e: level for e, level in prior.get("streaks", {}).items() if e in day["linked"]}
    old_boards = prior.get("sealed_ids")
    conflicting = old_boards is not None and any(
        (e in old_boards) != (counts[e] > 0) for e in counts.keys() & day["linked"])
    if conflicting or any(previous[key] != counts[key] for key in previous.keys() & counts.keys()):
        market["facts"].append("前日连板与已核历史冲突，梯队待核")
        return {}
    start = previous | counts
    current = {e: 0 for e in rows if e not in sealed}
    current.update({e: start[e] + 1 for e in sealed if e in start})
    if len(current) == len(rows):
        market["height"] = max(current.values())
    # Require both full daily rosters. A disappearance is not a failed promotion.
    if old_boards is None or not day["comparable"]:
        return current
    # Two complete close rosters establish overall continuation even when
    # levels before the first close are unknown. Never infer a level from it.
    if old_boards and old_boards <= previous.keys() and not day["basis_gaps"]:
        market["prior_chain"] = {e: previous[e] for e in old_boards}
    if old_boards:
        market["promotion_pct"] = _percent(Fraction(len(sealed & old_boards), len(old_boards)))
    if not rows.keys() <= start.keys():
        return current
    cohorts = defaultdict(list)
    for entity in rows:
        if start[entity]:
            cohorts[start[entity]].append(entity in sealed)
    for level, entries in sorted(cohorts.items()):
        market["ladder"].append(dict(level=level, total=len(entries), promoted=sum(entries),
                                     pct=_percent(Fraction(sum(entries), len(entries)))))
    return current


def _at_close(record, close, cutoff, verified):
    if not record.get("source_time") or not record.get("received_time"):
        return False
    source = parse_timestamp(record["source_time"])
    return close <= source <= cutoff and source <= parse_timestamp(record["received_time"]) <= verified


def _market(run, view, rows, evidence, prior):
    breadth = run.get("breadth") or {}
    size = breadth.get("universe_size")
    full = bool(size and size == breadth["qualified_observed"])
    complete = full and size == len(rows)
    if complete:
        _require(all(view[k] == breadth["qualified_" + k] for k in ("up", "flat", "down")))
    width = Fraction(breadth["qualified_up"], size) if full else None
    indexes = {i["name"]: _change(i["close"], i["prior"]) for i in (run.get("context") or {}).get("indexes", [])}
    roles = evidence.get("index_roles", {})
    trend = indexes.get(roles.get("trend"))
    split = _delta(indexes.get(roles.get("large")), indexes.get(roles.get("small")))
    market = dict(trade_date=run["trade_date"], count=len(rows), size=size, complete=complete,
                  breadth_complete=full, up_pct=_percent(width) if full else None,
                  breadth_change_pp=_delta(width, prior.get("width")),
                  trend_name=roles.get("trend"), large_name=roles.get("large"), small_name=roles.get("small"),
                  trend_pct=_percent(trend) if trend is not None else None, large_small_pp=split,
                  facts=[], **_totals(view, rows.values(), complete))
    names = {e: r.get("name") for e, r in rows.items()}
    old_names = prior.get("names", {})
    shared = names.keys() & old_names.keys()
    linked = {e for e in shared if names[e] and names[e] == old_names[e]}
    if linked != shared:
        market["facts"].append("同码证券名称变化或缺失，身份延续待核，暂停跨期比较")
    switched = {e for e in linked if any(rows[e].get(k) != prior["rows"][e].get(k)
                                         for k in ("quote_source", "_stock_series"))}
    if switched:
        market["facts"].append("逐股行情来源变化，暂停跨期比较")
        linked -= switched
    gaps = set()
    for e, row in rows.items():
        old = prior["rows"][e] if e in linked else {}
        adj = row.get("adjustment")
        if (basis_changed(adj, old.get("adjustment"))
                or old and Decimal(row["prior"]) != Decimal(old["price"])
                or old and adj and adj["previous_trade_date"] != prior["market"]["trade_date"]):
            gaps.add(e)
    if gaps:
        market["facts"].append("存在权益变动、复权因子或前收断点，暂停相关梯队和跨期比较")
        linked -= gaps
    comparable = linked == names.keys() == old_names.keys()
    previous = prior["market"] if comparable else {}
    for key, field in (("volume", "volume_change_pct"), ("amount_cny", "amount_change_pct")):
        market[field] = _ratio(market[key], previous.get(key))
    if not complete:
        market["facts"].append("全市场名册与逐股覆盖未对齐，仅保留已核范围")
    if trend is not None and market["volume_change_pct"] is not None:
        old = previous["volume"]
        if trend < 0 and int(market["volume"]) > int(old):
            market["facts"].append("参照指数下跌，市场成交量增加")
        elif trend > 0 and int(market["volume"]) < int(old):
            if (roles.get("trend") == prior.get("trend_name") and prior.get("trend") is not None
                    and prior["trend"] < 0):
                market["facts"].append("参照指数由跌转涨，市场缩量反弹")
            else:
                market["facts"].append("参照指数上涨，市场成交量减少")
    sealed_ids = None
    if market["sealed"] is not None:
        sealed_ids = {e for e, r in rows.items() if limit_result(r["bar"]) == "收盘涨停"}
    changes = {e: _change(r["price"], r["prior"]) for e, r in rows.items()}
    mean = sum(changes.values()) / len(rows) if complete else None
    close = parse_timestamp(run["trade_date"] + "T15:00:00+08:00")
    cutoff = parse_timestamp(run["as_of"])
    verified = parse_timestamp(run.get("verified_at", run["as_of"]))
    timed = (cutoff.astimezone(CHINA).date() == close.date() and cutoff <= verified
             and all(_at_close(r, close, cutoff, verified) for r in rows.values()))
    # A mean return of today's named stocks is neither a backtest nor a fill.
    market["profit_pct"] = _percent(mean) if timed and complete else None
    premium = None
    previous_seals = prior.get("sealed_ids")
    market.update(previous_sealed_return_pct=None, previous_sealed_count=None)
    if timed and prior.get("timed") and complete and comparable and previous_seals is not None:
        market["previous_sealed_count"] = len(previous_seals)
        if previous_seals:
            premium = sum(changes[e] for e in previous_seals) / len(previous_seals)
            market["previous_sealed_return_pct"] = _percent(premium)
    day = dict(market=market, premium=premium, width=width, mean=mean, sealed_ids=sealed_ids,
               timed=timed, changes=changes, rows=rows, unlinked=(shared - linked) | gaps, verified=verified,
               basis_gaps=gaps,
               names=names, linked=linked, comparable=comparable, trend=trend, trend_name=roles.get("trend"))
    day["streaks"] = _ladder(day, evidence, prior, sealed_ids)
    return day


def _distinct_measures(members):
    for raw in ([r.get("amount") for r in members], [r.get("bar", {}).get("volume") for r in members]):
        values = [Decimal(v) for v in raw if v is not None]
        if len(set(values)) != len(members) or min(values) <= 0:
            return False
    return len(members) > 1


def _roles(claims, usable):
    return [dict(entity_id=c["entity_id"], role=c["role"] if usable else None,
                 basis=c["basis"] if usable else "成分、量额有缺失或并列，原角色待核") for c in claims]


def _excess(flow, amount):
    return amount is not None and Decimal(flow["net_cny"]).copy_abs() > Decimal(amount)


def _disclosed(flow, amount):
    """Estimates remain in the source panel. Turnover is only an upper bound."""
    if not flow or flow["estimated"] or amount is None or _excess(flow, amount):
        return None
    return Decimal(flow["net_cny"])


def _flow_view(day, flows):
    """Do not present a rejected net flow as an independent fact on the same page."""
    result = []
    for flow in flows:
        scope, name = flow["scope"], flow["name"]
        if scope == "stock":
            amount = day["rows"][name].get("amount")
        elif scope == "market":
            amount = day["market"]["amount_cny"]
        else:
            amount = day["groups"][scope, name]["sector"]["amount_cny"]
        result.append(dict(flow, net_cny=None, conflict=True) if _excess(flow, amount) else flow)
    return result


def _observed_roles(sector, day, prior, comparable, flows, mean):
    """Use the same sealed ladder as auction/relay. Timing here is in days.

    A close confirms neither the minute of the first seal nor a tradable fill.
    A later catch-up or a retreat needs a second, comparable close and the
    stock's own reported money direction, never its sector's flow.
    """
    ids, name = sector["members"], sector["name"]
    sealed = day["sealed_ids"].intersection(ids)
    rows, moves, streaks = day["rows"], day["changes"], day["streaks"]
    if not sealed <= streaks.keys() or any(moves[e] <= 0 for e in sealed):
        return []
    ladder = sector_roles((e, name, streaks[e], Decimal(rows[e]["amount"])) for e in sealed)
    leader = next((e for e, (role, _, _) in ladder.items() if role == "龙头"), None)
    # Equal returns share a rank. They cannot settle a role tie. The sealed
    # ladder above uses streak and amount, independent of the input ordering.
    ranks = {}
    for position, change in enumerate(sorted((moves[e] for e in ids), reverse=True), 1):
        ranks.setdefault(change, position)
    result = []
    for e in ids:
        row = rows[e]
        net = _disclosed(flows.get(("stock", e)), row["amount"])
        role = None
        if e in ladder:
            role, height, count = ladder[e]
            basis = f"同组封板 {count} 只，{height} 板，按连板高度与成交额排梯队"
            if role == "中军":
                basis += "，前排之外成交额最高"
            if role == "跟风" and leader and streaks[leader] > height:
                basis += "，本轮连续封板起始日晚于龙头"
        elif comparable and net is not None:
            old = prior["rows"][e]
            if Decimal(old["price"]) != Decimal(row["prior"]):
                continue
            if e in prior["sealed_ids"] and moves[e] < min(0, mean) and net < 0:
                role, basis = "掉队", "前日封板，今日下跌并跑输同组，个股净流出"
            elif (leader and leader in prior["sealed_ids"] and e not in prior["sealed_ids"]
                  and prior["changes"][e] <= 0 and moves[e] > max(0, mean) and net > 0
                  and Decimal(row["amount"]) > Decimal(old["amount"])
                  and int(row["bar"]["volume"]) > int(old["bar"]["volume"])):
                role, basis = "补涨", "现龙头前日已封板、本股未涨，今日放量增额跑赢同组，个股净流入"
        if role:
            result.append(dict(entity_id=e, role=role, basis=basis,
                               return_rank=ranks[moves[e]] if len(ids) >= 5 else None,
                               net_cny=str(net) if net is not None else None))
    return result


def _leadership(sector, old, ready, comparable, moves, strength, flow):
    """Describe participation, not a new score or a source of eligibility.

    V6_BO 9afcee50, daily-sector-strength.js and market-sector-stock-linkage.js:
    five-name breadth, median and top-two share. Require full coverage here.
    """
    sector.update(breadth_pct=None, median_pct=None, concentration_pct=None, net_cny=None,
                  flow_change_cny=None, leadership=None, leading_days=None,
                  leadership_basis="成分、收盘量价或梯队依据不足")
    if not sector["complete"]:
        return
    positives = sorted((r for r in moves if r > 0), reverse=True)
    width = Fraction(len(positives), len(moves))
    concentration = sum(positives[:2]) / sum(positives) if positives else None
    middle = median(moves)
    sector.update(breadth_pct=_percent(width), median_pct=_percent(middle),
                  concentration_pct=_percent(concentration) if positives else None)
    net = _disclosed(flow, sector["amount_cny"])
    if net is not None:
        sector["net_cny"] = str(net)
        if comparable and old["flow_basis"] == flow["basis"] and old["sector"]["net_cny"] is not None:
            with localcontext(Context(prec=544)):
                sector["flow_change_cny"] = str(net - Decimal(old["sector"]["net_cny"]))
    if not ready:
        return
    if len(moves) < 5:
        sector["leadership_basis"] = "实核成分不足五只，不据此判断主线"
        return
    if net is None:
        sector["leadership_basis"] = "缺板块同口径非估算净流，成交额不能替代"
        return
    # A comparable disclosed flow does not resolve yesterday's conflicting
    # leadership evidence. Today can still qualify on its own observations.
    last = old["sector"] if sector["flow_change_cny"] is not None else {}
    if last.get("mainline_conflict"):
        last = {}
    if (last.get("leadership") == "active"
            and net < 0 and strength < 0 and middle < 0 and sector["sealed"] < last["sealed"]):
        sector.update(leadership="fading", leadership_basis="前期强势，今日跑输市场、中位数转负、封板减少且净流转负")
    elif concentration is not None and concentration >= Fraction(7, 10):
        sector["leadership_basis"] = "前两股占正涨幅七成及以上，涨幅集中"
    elif (strength > 0 and sum(moves) > 0 and middle > 0 and width >= Fraction(3, 5) and net > 0
          and any(r["role"] == "龙头" for r in sector["observed_roles"])):
        sector.update(leadership="active", leading_days=(last.get("leading_days") or 0) + 1,
                      leadership_basis="跑赢市场，六成以上上涨且涨幅分散，有封板龙头及板块净流入")
    else:
        sector["leadership_basis"] = "量价、扩散、封板与净流未同向确认"


def _role_conflicts(reported, observed):
    by_id = {r["entity_id"]: r["role"] for r in observed}
    owners = {role: e for e, role in by_id.items() if role in ("龙头", "龙二", "中军")}
    conflicts = set()
    for claim in reported:
        e, role = claim["entity_id"], claim["role"]
        if role and e in by_id and by_id[e] != role:
            conflicts.add(e)
        if role in owners and owners[role] != e:
            conflicts.update((e, owners[role]))
    return sorted(conflicts)


def _sectors(run, view, rows, evidence, day, prior):
    groups = {("industry", s["name"]): s for s in view["sectors"]}
    context = run.get("context") or {}
    definitions = {key: dict(size=g["size"], members=g["members"], mainline=None,
                             effective_at=context.get("membership_at")) for key, g in groups.items()}
    definitions.update({(g["kind"], g["name"]): g for g in evidence.get("memberships", ())})
    claims = defaultdict(list)
    for claim in evidence.get("roles", ()):
        claims[claim["kind"], claim["name"]].append(claim)
    close = parse_timestamp(run["trade_date"] + "T15:00:00+08:00")
    known = parse_timestamp(evidence["known_at"]) if evidence.get("known_at") else None
    timely = (day["timed"] and known is not None and close <= known <= parse_timestamp(run["as_of"])
              and _at_close(evidence, close, known, day["verified"]))
    flows = {(f["scope"], f["name"]): f for f in evidence.get("flows", ())} if timely else {}
    result = {}
    for key, definition in definitions.items():
        kind, name = key
        members = [rows[e] for e in definition["members"]]
        at = definition["effective_at"]
        complete = bool(at and parse_timestamp(at) <= close and len(members) == definition["size"])
        group = groups[key] if key in groups else _summary(members)
        totals = _totals(group, members, complete)
        moves = [day["changes"][e] for e in definition["members"]]
        mean = sum(moves) / len(moves)
        strength = mean - day["mean"] if complete and day["mean"] is not None else None
        old = prior.get("groups", {}).get(key, {})
        ids = set(definition["members"])
        comparable = old.get("ids") == ids and day["comparable"]
        distinct = complete and _distinct_measures(members)
        ready = (distinct and timely and name != "未知" and strength is not None and day["sealed_ids"] is not None
                 and (not definition.get("known_at") or parse_timestamp(definition["known_at"]) <= known)
                 and ids.isdisjoint(day["unlinked"])
                 and all(rows[e].get("name") and e in day["streaks"] for e in ids))
        paired = comparable and old["ready"]
        sector = dict(kind=kind, name=name, members=definition["members"], count=len(members), size=definition["size"], complete=complete,
                      effective_at=at, mean_pct=group["mean_pct"] if complete else None,
                      relative_pct=_percent(strength) if strength is not None else None,
                      relative_change_pp=_delta(strength, old.get("strength")) if comparable else None,
                      diffusion_pct=_percent(Fraction(totals["sealed"], len(members)))
                      if totals["sealed"] is not None else None,
                      mainline=definition["mainline"] if complete else None,
                      reported_roles=_roles(claims[key], distinct), **totals)
        observed = _observed_roles(sector, day, prior, paired, flows, mean) if ready else []
        sector.update(observed_roles=observed, roles=sector["reported_roles"] or observed)
        _leadership(sector, old, ready, paired, moves, strength, flows.get(key))
        sector["mainline_conflict"] = bool(sector["mainline"] and sector["leadership"] and
                                           sector["mainline"]["state"] != sector["leadership"])
        sector["conflicts"] = _role_conflicts(sector["reported_roles"], observed)
        sector["members_changed"] = old["ids"] != ids if old else None
        if old.get("ids") == ids and not ids <= day["linked"]:
            sector["members_changed"] = None
        for measure, change in (("amount_cny", "amount_change_pct"), ("volume", "volume_change_pct")):
            baseline = old["sector"][measure] if comparable else None
            sector[change] = _ratio(sector[measure], baseline)
        point = dict(trade_date=run["trade_date"], count=sector["count"], size=sector["size"],
                     effective_at=at, relative_pct=sector["relative_pct"], volume=sector["volume"],
                     amount_cny=sector["amount_cny"], sealed=sector["sealed"],
                     leadership=None if sector["mainline_conflict"] else sector["leadership"],
                     net_cny=sector["net_cny"], breadth_pct=sector["breadth_pct"])
        track = old.get("track", [])
        track.append(point)
        result[key] = dict(ids=ids, strength=strength, track=track, sector=sector, ready=ready,
                           flow_basis=flows.get(key, {}).get("basis"))
    return result


def _changes(day, previous):
    """Opposite, comparable changes do not prove a transfer of the same money."""
    market = day["market"]
    market["leadership_changes"] = []
    switch = defaultdict(lambda: dict(fading=[], rising=[]))
    for key, group in day["groups"].items():
        sector = group["sector"]
        if sector["flow_change_cny"] is None or sector["mainline_conflict"]:
            continue
        earlier = previous["groups"][key]
        if earlier["sector"]["mainline_conflict"]:
            continue
        kind, name = key
        if sector["leadership"] == "fading":
            switch[kind]["fading"].append(name)
        if (sector["leadership"] == "active" and earlier["strength"] < 0
                and Decimal(earlier["sector"]["net_cny"]) < 0):
            switch[kind]["rising"].append(name)
    for kind, groups in switch.items():
        if groups["fading"] and groups["rising"]:
            market["leadership_changes"].append(dict(kind=kind, **groups))
            label = "行业" if kind == "industry" else "概念"
            market["facts"].append(f"{label}重心变化，{'、'.join(groups['fading'])}退潮，"
                                   f"{'、'.join(groups['rising'])}转强")


def _history(run, runs):
    cutoff = parse_timestamp(run["as_of"])
    through = parse_timestamp(run.get("verified_at", run["as_of"]))
    earlier = defaultdict(list)
    for item in runs:
        if (item["mode"] == run["mode"] and item["trade_date"] < run["trade_date"]
                and parse_timestamp(item["as_of"]) <= cutoff
                and parse_timestamp(item.get("verified_at", item["as_of"])) <= through):
            earlier[item["trade_date"]].append(item)
    chain = [run]
    while True:
        day = (chain[-1].get("rotation_evidence") or {}).get("previous_trade_date")
        if not day or len(earlier[day]) != 1 or day != _previous(chain[-1]["trade_date"]):
            break
        newer, previous = chain[-1], earlier[day][0]
        at = parse_timestamp(previous["as_of"])
        verified = parse_timestamp(previous.get("verified_at", previous["as_of"]))
        rows = previous["rows"]
        if (at.astimezone(CHINA).date() != date.fromisoformat(day)
                or not at <= verified <= parse_timestamp(newer.get("verified_at", newer["as_of"]))
                or not rows or len({r["entity_id"] for r in rows}) != len(rows)
                or any(previous.get(k) != newer.get(k) for k in ("source", "benchmark_source", "_market_series"))
                or any((previous.get(k) or {}).get("source") != (newer.get(k) or {}).get("source")
                       for k in ("context", "breadth", "rotation_evidence"))):
            break
        chain.append(previous)
    return reversed(chain)


def _risk(rows):
    verdicts = [(state, reason) for row in rows for label, state, reason in row.get("risk", []) if label == "市场"]
    clear = len(verdicts) == len(rows) and all(s == "clear" for s, _ in verdicts)
    state = "block" if any(s == "block" for s, _ in verdicts) else "clear" if clear else "unknown"
    return dict(state=state, reasons=list(dict.fromkeys(reason for _, reason in verdicts)))


def _focus(sectors, rows):
    """Names to observe next session. No pooling, scoring or signal side effects."""
    candidates, excluded = set(), set()
    for sector in sectors:
        if sector["leadership"] == "fading" or sector["mainline_conflict"]:
            excluded.update(sector["members"])
        excluded.update(sector["conflicts"])
        for role in sector["observed_roles"]:
            e = role["entity_id"]
            if role["role"] == "掉队":
                excluded.add(e)
            if (sector["leadership"] == "active" and role["role"] in ("龙头", "龙二", "中军")
                    and role["net_cny"] is not None and Decimal(role["net_cny"]) > 0):
                row = rows[e]
                risk = row.get("risk", ())
                if (row["status"] in ("eligible", "observe") and not row.get("event_hold")
                        and {label for label, _, _ in risk} == {"市场", "板块", "公告"}
                        and all(state == "clear" for _, state, _ in risk)):
                    candidates.add(e)
    return sorted(candidates - excluded)


def _theme_flows(day, prior):
    """9afcee50 pattern-evidence.mjs 124–126. One fact for 35:1 and 31:2.

    Compare the two disclosed flows *today*. This is independent of the
    stronger, two-day reversal required for formal leadership_changes.
    """
    if not day["comparable"] or not day["market"]["complete"] or not prior["market"]["complete"]:
        return []

    def main(frame):
        picks = frame["reported_main"]
        if len(picks) == 1:
            key, = picks
            group = frame["groups"][key]
            if group["ready"] and not group["sector"]["mainline_conflict"]:
                return key
        return None

    old, new = main(prior), main(day)
    if not old or not new or old == new or old not in day["groups"]:
        return []
    before, after = day["groups"][old], day["groups"][new]
    if (not before["ready"] or before["sector"]["mainline_conflict"]
            or prior["groups"][old]["ids"] != before["ids"]
            or not before["flow_basis"] or before["flow_basis"] != after["flow_basis"]):
        return []
    left, right = before["sector"]["net_cny"], after["sector"]["net_cny"]
    if left is None or right is None:
        return []
    result = "符合" if Decimal(left) < 0 < Decimal(right) else "未满足"
    return [f"新老题材净额分流{result}。同日同口径，昨日主线 {old[1]} 净额 {left} 元，"
            f"今日主线 {new[1]} 净额 {right} 元。仅核旧负新正，不能据此认定资金转移"]


def _cohorts(day, prior):
    """Research comparisons only. Use prior members even when they lost their seal."""
    notes = []
    if not day["timed"] or day["sealed_ids"] is None:
        return notes
    levels = set(day["streaks"].values()) - {0}
    if levels and max(levels) <= 100 and day["market"]["height"] is not None:
        gaps = max(levels)-len(levels)
        notes.append(f"当日封板梯队从首板到最高板缺 {gaps} 个层级")
    premium = day["premium"]
    if premium is None:
        return notes
    previous = prior.get("premium")
    if previous is not None and previous < 0 and premium > previous:
        notes.append(f"连续两日各自昨涨停队列的等权溢价修复 {_percent(premium-previous)} 个百分点")
    sealed, heights = prior["sealed_ids"], prior["streaks"]
    if (not sealed <= heights.keys() or not day["streaks"]
            or not all(1 <= heights[e] <= 100 for e in sealed)):
        return notes
    top = max(heights[e] for e in sealed)
    changes = day["changes"]
    highest = [changes[e] for e in sealed if heights[e] == top]
    avg = sum(highest)/len(highest)
    if top >= 2 and avg < 0:
        notes.append(f"昨日最高 {top} 板队列共 {len(highest)} 只，今日等权涨跌 {_percent(avg)}%")
    # A concept label on only a subset of yesterday's sealed names cannot
    # establish a unique leader. Never break ties using today's outcome.
    themes = [(name, group["ids"] & sealed) for (kind, name), group in prior["groups"].items()
              if kind == "concept" and group["ready"] and not group["sector"]["conflicts"]]
    if set().union(*(ids for _, ids in themes)) != sealed:
        return notes
    for name, ids in themes:
        if len(ids) < 2:
            continue
        level = max(heights[e] for e in ids)
        leaders = [e for e in ids if heights[e] == level]
        if level >= 2 and len(leaders) == 1:
            leader, = leaders
            rest = ids - {leader}
            gap = changes[leader]-sum(changes[e] for e in rest)/len(rest)
            notes.append(f"{name} 昨日唯一最高板相对同题材其余 {len(rest)} 只昨封板股，今日溢价差 {_percent(gap)} 个百分点")
    return notes


def rotation(run, runs=()):
    """Read only previously verified daily views, from oldest to this decision."""
    from .market_mood import close_metrics, close_mood
    from .market_cycle import formal
    previous, series, cycle = {}, [], []
    for item in _history(run, runs):
        rows = {row["entity_id"]: row for row in item["rows"]}
        _require(len(rows) == len(item["rows"]) and rows)
        evidence = item.get("rotation_evidence") or {}
        view = item.get("market_view") or overview(item)
        day = _market(item, view, rows, evidence, previous)
        day["groups"] = _sectors(item, view, rows, evidence, day, previous)
        # Count even an incomplete competing claim before deciding uniqueness.
        day["reported_main"] = [(g["kind"], g["name"]) for g in evidence.get("memberships", ())
                                if g["kind"] == "concept" and (g["mainline"] or {}).get("state") == "active"]
        _changes(day, previous)
        if item is run:
            research = _cohorts(day, previous) + _theme_flows(day, previous)
        close_metrics(day, previous)
        series.append(day["market"])
        point = formal(day, previous, item)
        point["level"], point["phase"] = close_mood(series)["relay"]
        cycle.append(point)
        previous = day
    sectors = [g["sector"] | {"track": g["track"]} for g in day["groups"].values()]
    source = {k: evidence[k] for k in ("source", "source_time", "received_time", "known_at") if k in evidence}
    risk = _risk(run["rows"])
    return dict(cycle=cycle, mood=close_mood(series), cohort_research=research, market=day["market"], series=series, sectors=sectors, attribution=source,
                focus=_focus(sectors, rows) if risk["state"] == "clear" else [],
                flows=_flow_view(day, evidence.get("flows", [])), etfs=evidence.get("etfs", []), risk=risk)
