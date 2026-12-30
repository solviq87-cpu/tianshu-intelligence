"""Dated, descriptive market comparisons. Never assigns scores or eligibility."""

from collections import defaultdict
from datetime import date
from decimal import Decimal
from fractions import Fraction
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, normalized_id
from .market import _change, _percent, _positive, _summary, overview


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
    from .pool_archive import _previous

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


def _mean(rows):
    return sum(_change(r["price"], r["prior"]) for r in rows) / len(rows)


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
    counts = evidence.get("previous_streaks", {})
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
    if old_boards is None or not day["comparable"] or not rows.keys() <= start.keys():
        return current
    cohorts = defaultdict(list)
    for entity in rows:
        if start[entity]:
            cohorts[start[entity]].append(entity in sealed)
    for level, entries in sorted(cohorts.items()):
        market["ladder"].append(dict(level=level, total=len(entries), promoted=sum(entries),
                                     pct=_percent(Fraction(sum(entries), len(entries)))))
    total = sum(g["total"] for g in market["ladder"])
    if total:
        market["promotion_pct"] = _percent(Fraction(sum(g["promoted"] for g in market["ladder"]), total))
    return current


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
        sealed_ids = {e for e, r in rows.items() if Decimal(r["price"]) == Decimal(r["bar"]["upper_limit"])}
    day = dict(market=market, width=width, mean=_mean(rows.values()) if complete else None, sealed_ids=sealed_ids,
               names=names, linked=linked, comparable=comparable, trend=trend, trend_name=roles.get("trend"))
    day["streaks"] = _ladder(day, evidence, prior, sealed_ids)
    return day


def _roles(claims, members, complete):
    if not claims:
        return []
    usable = complete and len(members) > 1
    for raw in ([r.get("amount") for r in members], [r.get("bar", {}).get("volume") for r in members]):
        values = [Decimal(v) for v in raw if v is not None]
        usable = usable and len(set(values)) == len(members) and min(values) > 0
    return [dict(entity_id=c["entity_id"], role=c["role"] if usable else None,
                 basis=c["basis"] if usable else "成分、量额有缺失或并列，原角色待核") for c in claims]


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
    result = {}
    for key, definition in definitions.items():
        kind, name = key
        members = [rows[e] for e in definition["members"]]
        at = definition["effective_at"]
        complete = bool(at and parse_timestamp(at) <= close and len(members) == definition["size"])
        group = groups[key] if key in groups else _summary(members)
        totals = _totals(group, members, complete)
        strength = _mean(members) - day["mean"] if complete and day["mean"] is not None else None
        old = prior.get("groups", {}).get(key, {})
        ids = set(definition["members"])
        comparable = old.get("ids") == ids and day["comparable"]
        sector = dict(kind=kind, name=name, members=definition["members"], count=len(members), size=definition["size"], complete=complete,
                      effective_at=at, mean_pct=group["mean_pct"] if complete else None,
                      relative_pct=_percent(strength) if strength is not None else None,
                      relative_change_pp=_delta(strength, old.get("strength")) if comparable else None,
                      diffusion_pct=_percent(Fraction(totals["sealed"], len(members)))
                      if totals["sealed"] is not None else None,
                      mainline=definition["mainline"] if complete else None,
                      roles=_roles(claims[key], members, complete), **totals)
        sector["members_changed"] = old["ids"] != ids if old else None
        if old.get("ids") == ids and not ids <= day["linked"]:
            sector["members_changed"] = None
        for measure, change in (("amount_cny", "amount_change_pct"), ("volume", "volume_change_pct")):
            baseline = old["sector"][measure] if comparable else None
            sector[change] = _ratio(sector[measure], baseline)
        point = dict(trade_date=run["trade_date"], count=sector["count"], size=sector["size"],
                     effective_at=at, relative_pct=sector["relative_pct"], volume=sector["volume"],
                     amount_cny=sector["amount_cny"], sealed=sector["sealed"])
        track = old.get("track", [])
        track.append(point)
        result[key] = dict(ids=ids, strength=strength, track=track, sector=sector)
    return result


def _history(run, runs):
    from .pool_archive import _previous
    cutoff = parse_timestamp(run["as_of"])
    earlier = defaultdict(list)
    for item in runs:
        if (item["mode"] == run["mode"] and item["trade_date"] < run["trade_date"]
                and parse_timestamp(item["as_of"]) <= cutoff):
            earlier[item["trade_date"]].append(item)
    chain = [run]
    while True:
        day = (chain[-1].get("rotation_evidence") or {}).get("previous_trade_date")
        if not day or len(earlier[day]) != 1 or day != _previous(chain[-1]["trade_date"]):
            break
        previous = earlier[day][0]
        if parse_timestamp(previous["as_of"]).astimezone(CHINA).date() != date.fromisoformat(day):
            break
        chain.append(previous)
    return reversed(chain)


def _risk(rows):
    verdicts = [(state, reason) for row in rows for label, state, reason in row.get("risk", []) if label == "市场"]
    clear = len(verdicts) == len(rows) and all(s == "clear" for s, _ in verdicts)
    state = "block" if any(s == "block" for s, _ in verdicts) else "clear" if clear else "unknown"
    return dict(state=state, reasons=list(dict.fromkeys(reason for _, reason in verdicts)))


def rotation(run, runs=()):
    """Read only previously verified daily views, from oldest to this decision."""
    previous, series = {}, []
    for item in _history(run, runs):
        rows = {row["entity_id"]: row for row in item["rows"]}
        _require(len(rows) == len(item["rows"]) and rows)
        evidence = item.get("rotation_evidence") or {}
        view = item.get("market_view") or overview(item)
        day = _market(item, view, rows, evidence, previous)
        day["groups"] = _sectors(item, view, rows, evidence, day, previous)
        series.append(day["market"])
        previous = day
    sectors = [g["sector"] | {"track": g["track"]} for g in day["groups"].values()]
    source = {k: evidence[k] for k in ("source", "source_time", "received_time", "known_at") if k in evidence}
    return dict(market=day["market"], series=series, sectors=sectors, attribution=source,
                flows=evidence.get("flows", []), etfs=evidence.get("etfs", []), risk=_risk(run["rows"]))
