"""Freeze the original rule evidence once, alongside the unchanged formal signals."""

from collections import Counter
from contextlib import contextmanager
from datetime import date
from decimal import Context, Decimal, localcontext
from fractions import Fraction
import json
from pathlib import Path
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _exchange_close, _quote_number, normalized_id
from .batch import _read as read_archive
from .chart_evidence import _visible
from .facts import CLOSING_AMOUNTS, _bound_payload, _canonical, _check, _fingerprint, _previous, snapshotter
from .journal import _checked_runs, _transaction, _utc
from .pool_filters import RELAY_FIELDS, _board, _relay_conflict, scan_prefilter
from . import candidate_measures
from .daily_patterns import QuantRanks, _bars
from .market import SHANGHAI_COMPOSITE, _change, basis_changed, limit_result
from .strategy import observed_volume_ratio
from .movement import closing_move, merge_movements
from .pools import _member, analyze_patterns, project_pools
from .frontier import FRONTIER_FIELDS, frontier_pools, frontier_row, prepare_frontier
from .pool_receipt import MARKET_FIELDS, sequence, identities
from .shortline import SHORTLINE_FIELDS
from .shortline_research import auction_evidence, observations as short_observations
from .relay import RELAY_SCAN_FIELDS, prepare_relay
from .preseal import PRESEAL_FIELDS
from .catchup import CATCHUP_FIELDS
from .candidate_scan import closing_funds
from .system_picks import SYSTEM_PICKS_FIELDS, scan_receipt
from .reserve import RESERVE_FIELDS
from .auction import AUCTION_FIELDS
from .session import MOMENTUM_FIELDS
from .session_receipt import _decode, reconcile_preseal, reconcile_screen, unresolved_stops
from .wash_pool import WASH_POOL_FIELDS, wash_pool_projection
from .wash import WASH_FIELDS, wash_evidence
from .research_rules import (block_playbooks, extended_observations, public_observations,
                             research_evidence, research_start)


_FIELDS = {
    "sector_limit_count", "sector_pct", "profit_pct", "seal_amount_cny", "streak", "breaks", "quant_prior",
    "auction_amount_cny", "auction_price", "auction_minutes", "whale", "whale_net_cny",
    "lhb_net_cny", "main_inflow_cny", "main_inflow_3d_cny", "float_cap_cny", "total_cap_cny",
}
_RESEARCH = ("field", "unit", "value", "observed_at", "recorded_at")
_POOL_VERSION = "9afcee50a5de318aa48b6bfa10e152120ec534f1"


def validate_market_packets(market, close, verified, known, replay):
    sealed = None
    scope = {"frontier": FRONTIER_FIELDS, "shortline": MARKET_FIELDS + SHORTLINE_FIELDS,
             "preseal": MARKET_FIELDS + PRESEAL_FIELDS, "catchup": MARKET_FIELDS + CATCHUP_FIELDS,
             "system_picks": MARKET_FIELDS + SYSTEM_PICKS_FIELDS, "reserve": MARKET_FIELDS + RESERVE_FIELDS,
             "auction": MARKET_FIELDS + AUCTION_FIELDS, "momentum": MARKET_FIELDS + MOMENTUM_FIELDS,
             "wash_pool": MARKET_FIELDS + WASH_POOL_FIELDS, "relay": MARKET_FIELDS + RELAY_SCAN_FIELDS}
    for key, fields in scope.items():
        if key not in market:
            continue
        raw = {"system_picks": "raw_scan", "preseal": "snapshots"}.get(key)
        if raw and raw in market[key]["payload"]:
            fields = MARKET_FIELDS + (raw,)
        p = _bound_payload(market[key], market, "CN:market:A", fields, close, verified, known, replay)
        if key != "frontier":
            observed = sequence(p["current_seals"])
            if observed is not None:
                current = identities(observed)
                _check(sealed is None or current == sealed, "原池对同日封板名单的核对结果存在冲突")
                sealed = current


def _pattern_values(ev, bar=None, amount=None):
    values = dict(ev.get("pattern_inputs", {}).get("payload", {}).get("values", {}))
    for field, packet in ev.get("measurements", {}).items():
        if field in CLOSING_AMOUNTS:
            value = packet["payload"][field]
            _check(values.setdefault(field, value) == value, "同股选股原件与分源主力净额或市值冲突")
    if "main_inflow_cny" in values and amount is not None:
        _check(abs(Fraction(values["main_inflow_cny"])) <= Decimal(amount), "同股主力净额超出当日成交额")
    for key in ("float_cap_cny", "total_cap_cny"):
        if bar and key in bar:
            _check(key not in values or Decimal(bar[key]) == values[key], "市值原件冲突")
            values[key] = bar[key]
    if "float_cap_cny" in values and "total_cap_cny" in values:
        _check(Decimal(values["float_cap_cny"]) <= Decimal(values["total_cap_cny"]), "流通市值超过总市值")
    return values


def _available_at(packet):
    return max(map(parse_timestamp, (packet["source_time"], packet["received_time"], packet["payload"]["known_at"])))


def _closing_caps(rows, evidence):
    # _pattern_values has reconciled both values. Retain the first point at
    # which an equal receipt was actually available, even on historical replay.
    caps = {}
    for row in rows:
        stock = evidence[row["entity_id"]]
        key = row["snapshot_id"]
        for packet in (stock.get("bar"), stock.get("measurements", {}).get("float_cap_cny")):
            if not packet or "float_cap_cny" not in packet["payload"]:
                continue
            stamp = _available_at(packet)
            if key not in caps or stamp < caps[key][0]:
                caps[key] = stamp, packet["payload"]["float_cap_cny"]
    return caps


def _relay_turnovers(rows, evidence, quotes, scan_at):
    """Use the reconciled rate only if an original was available at the relay scan."""
    rates = {}
    for row in rows:
        if row["turnover"] is None:
            continue
        key = row["entity_id"]
        ev, quote = evidence[key], quotes[key]
        extra = ev.get("measurements", {}).get("turnover_pct")
        # A supplementary packet has its own clock. For a bare value only
        # the complete stock record gives us a proved availability time.
        available = extra is not None and _available_at(extra) <= scan_at
        if not available and max(map(parse_timestamp, (row["source_time"], row["received_time"]))) <= scan_at:
            if ev.get("turnover_pct") is not None or ev.get("turnover_bp") is not None:
                available = parse_timestamp(ev["known_at"]) <= scan_at
            if not available and quote["source"] == "SSE" and "raw_close" in quote:
                available = _exchange_close(quote)[1].get("turnover_bp") is not None
        if available:
            rates[row["snapshot_id"]] = row["turnover"]
    return rates


def _closing_facts(market, evidence, run):
    """Compare the same closing facts, never an earlier intraday observation."""
    facts, inputs = {}, {}

    def bind(key, field, value):
        if value is not None:
            _check(facts.setdefault((key, field), value) == value, "同股或同板块收盘原件有冲突")

    for entity, ev in evidence.items():
        measures = _pattern_values(ev)
        for k in ("float_cap_cny", "main_inflow_cny", "streak"):
            bind(entity, k, measures.get(k))
        if "wash" in ev:
            proof = ev["wash"]["payload"]
            bind(entity, "main_inflow_cny", proof["main_net_cny"])
            bind(entity, "main_pct", proof["main_pct"])
            bind(None, "market_mean_pct", proof["market_mean_pct"])
            bind(("sector", ev["sector"]), "sector_hot", proof["sector_hot"])

    if "wash_pool" in market:
        for item in sequence(market["wash_pool"]["payload"]["sector_funds"]) or ():
            bind(("sector", item["sector"]), "main_inflow_cny", item["net_cny"])
    if "auction" in market:
        for group in sequence(market["auction"]["payload"]["sectors"]) or ():
            for flow in group["flows"] or ():
                if flow["trade_date"] == market["trade_date"]:
                    bind(("sector", group["name"]), "main_inflow_cny", flow["main_net_cny"])
    if "relay" in market:
        for item in sequence(market["relay"]["payload"]["boards"]) or ():
            for field in ("streak", "main_inflow_cny", "main_pct"):
                bind(item["entity_id"], field, item[field])
    raw = market.get("system_picks", {}).get("payload", {}).get("raw_scan")
    if raw is not None:
        gate = raw.get("flow_gate")
        if gate is not None:
            _check(isinstance(gate, dict), "大单门槛字段无效")
            for item in sequence(gate.get("sectors")) or ():
                _check(isinstance(item, dict), "板块资金字段无效")
                bind(("sector", item.get("name")), "main_inflow_cny", item.get("main_inflow_cny"))
        items = sequence(raw["universe"]) or ()
        for item in items:
            for field in ("float_cap_cny", "main_inflow_cny", "main_pct"):
                bind(item["entity_id"], field, item[field])
        if (items and scan_receipt(run, market["system_picks"]) is not None
                and identities([i["entity_id"] for i in items]) == evidence.keys()):
            inputs = {i["entity_id"]: i for i in items}
    if "shortline" in market:
        p = market["shortline"]["payload"]
        for field in ("candidates", "preselection"):
            for item in sequence(p[field]) or ():
                bind(item["entity_id"], "streak", item["streak"])
    for field in ("reserve", "catchup"):
        if field not in market:
            continue
        for group in sequence(market[field]["payload"]["sectors"]) or ():
            bind(("sector", group["name"]), "main_inflow_cny", group["main_inflow_cny"])
            for item in sequence(group.get("seals")) or ():
                bind(item["entity_id"], "streak", item["streak"])
            for item in sequence(group["members"]) or ():
                for k in ("float_cap_cny", "main_inflow_cny", "main_pct", "streak"):
                    bind(item["entity_id"], k, item.get(k))
    return inputs


def _verify_intraday(con, run, packet, session):
    """Only compare overlapping fields. No closing value goes into a live feature."""
    raw = sequence(packet["payload"]["quotes"])
    if not raw:
        return
    quotes = {item["entity_id"]: item for item in raw}
    for row in run["rows"]:
        q = quotes.get(row["entity_id"])
        if not q:
            continue
        bar = row.get("bar") or {}
        for name, field in (("open", "open_cny"), ("upper_limit", "upper_limit_cny"), ("limit_pct", "limit_pct")):
            if name in bar and q[field] is not None:
                _check(Decimal(bar[name]) == q[field], "盘中开盘价、限幅或限价与当日不符")
        for daily, field, sign in ((row.get("amount"), "amount_cny", 1), (bar.get("volume"), "volume_shares", 1),
                                   (bar.get("high"), "high_cny", 1), (bar.get("low"), "low_cny", -1)):
            if daily is not None and q[field] is not None:
                _check(sign * Decimal(daily) >= sign * q[field], "盘中量额或区间超出同日原件")
    if not session:
        return
    mode = "intraday" if run["mode"] == "daily" else run["mode"]
    original = con.execute("SELECT * FROM captures WHERE mode=? AND trade_date=? AND batch_id=? AND as_of=?",
                           (mode, run["trade_date"], run["batch_id"], _utc(session["as_of"]))).fetchone()
    _check(bool(original), "盘中证据原件缺失")
    data, _ = _decode(original)
    for entry in data["observations"]:
        claim = entry["payload"] or {}
        q = quotes.get(entry["entity_id"])
        if (not q or entry["quality"] != "available" or claim.get("kind") != "trade"
                or _utc(entry["source_time"]) != _utc(q["source_time"])):
            continue
        for field, name in (("price_cny_unadjusted", "price_cny"), ("reference_close_cny", "reference_close_cny")):
            _check(q[name] in (None, claim[field]), "同刻原始盘中行情与动量原件冲突")
        if "board" in claim:
            for name in ("amount_cny", "seal_shares"):
                _check(q[name] in (None, claim["board"][name]), "同刻盘中封单或成交额冲突")


def _wash_previous(con, run):
    """Only a verified local predecessor can carry a position to the next day."""
    for key, source, record, digest in con.execute(
            """SELECT r.id,r.frozen,p.frozen,p.digest FROM runs r
               JOIN pool_batches p ON p.run_id=r.id WHERE r.mode=?
               ORDER BY r.trade_date DESC,r.id DESC""", (run["mode"],)):
        original = json.loads(source)
        entry = _read(con, key, original, record, digest)
        if "wash_journal" not in entry:
            continue
        journal = entry["wash_journal"]
        _check(all(journal[k] == original[k] for k in ("trade_date", "as_of", "mode", "batch_id"))
               and original["trade_date"] < run["trade_date"]
               and _utc(original.get("verified_at", original["as_of"])) <= _utc(run.get("verified_at", run["as_of"])),
               "洗盘跨日原件乱序、回填或批次不符")
        return journal
    return False


def _prior_day(con, run, packet):
    """A weekday step alone cannot certify yesterday's session."""
    if not packet:
        return None
    verified = (run.get("rotation_evidence") or {}).get("previous_trade_date")
    previous = packet["payload"]["previous_date"]
    if previous is None:
        return None
    _check(isinstance(previous, str) and date.fromisoformat(previous).isoformat() == previous
           and previous < run["trade_date"], "短线原件的前一交易日不符")
    rows = con.execute("""SELECT id FROM runs WHERE mode=? AND trade_date=? AND as_of<=?""",
                       (run["mode"], previous, _utc(run["as_of"])))
    for key, in rows:
        prior, = _checked_runs(con, key)
        if _utc(prior.get("verified_at", prior["as_of"])) > _utc(run.get("verified_at", run["as_of"])):
            continue
        if calendar := prior.get("next_session"):
            _check(calendar["trade_date"] == run["trade_date"] and verified in (None, previous),
                   "昨日交易日历与当前短线原件不符")
            verified = previous
    return verified


def validate_inputs(evidence, close, verified, known, replay, *, bar, amount):
    entity = evidence["entity_id"]

    def validate(packet, fields):
        return _bound_payload(packet, evidence, entity, fields, close, verified, known, replay)

    if "pattern_inputs" in evidence:
        claim = validate(evidence["pattern_inputs"], ("sector", "values"))
        fields = claim["values"]
        _check(claim["sector"] == evidence["sector"] and isinstance(fields, dict)
               and fields and fields.keys() <= _FIELDS, "选股分项缺少同板块原始字段")
        for key, value in fields.items():
            if key == "whale":
                _check(type(value) is bool, "席位结论必须有明确的原始判断")
            elif key == "quant_prior":
                _check(isinstance(value, dict) and value.get("entity_id") == entity
                       and _utc(value["known_at"]) <= _utc(claim["known_at"]), "量化平滑前态时点或证券不符")
            elif key == "auction_minutes":
                _check(isinstance(value, list), "竞价记录须为时序数组")
                for point in value:
                    _quote_number(point["price"])
                    if "volume" in point:
                        _check(type(point["volume"]) is int and 0 <= point["volume"] < 2**53,
                               "竞价成交量须为股数")
            else:
                _quote_number(value)
    if CLOSING_AMOUNTS.intersection(evidence.get("measurements", {})):
        _pattern_values(evidence, bar, amount)
    if "wash" in evidence:
        _check(validate(evidence["wash"], WASH_FIELDS)["sector"] == evidence["sector"], "洗盘行业与本批不符")
    if "relay_review" in evidence:
        validate(evidence["relay_review"], RELAY_FIELDS)
    if "research" in evidence:
        for packet in evidence["research"]:
            start = research_start(packet["payload"].get("field"), close)
            claim = _bound_payload(packet, evidence, entity, _RESEARCH, start, verified, known, replay)
            if claim["field"] == "fundFlowScore" and "fundFlowScore" in evidence.get("factors", {}):
                _check(claim["value"] == evidence["factors"]["fundFlowScore"], "研究资金强度和同批原分冲突")
        research_evidence(evidence["research"], entity, evidence["trade_date"], known)


def _bar_for(row, quote):
    if "bar" in row:
        return row["bar"]
    if "raw_close" in quote:
        return _exchange_close(quote)[1]["bar"]
    return {}


def _bar(run, row, bar):
    if not bar:
        return None
    prior = Decimal(row["prior"])
    if "limit_pct" in bar:
        # Limits for an ordinary A share are quoted in cents. Do not infer a
        # default percentage from the exchange or today's observed move.
        move = Fraction(prior) * Fraction(bar["limit_pct"]) / 100
        for key, sign, field in (("upper_limit", 1, "high"), ("lower_limit", -1, "low")):
            target = Fraction(prior) + sign * move
            if key in bar:
                _check(abs(target - Fraction(bar[key])) <= Fraction(1, 200), "适用限幅与当日限价冲突")
            _check(sign * (Fraction(bar[field]) - target) <= Fraction(1, 200), "日内价格超出给定限幅")
    if "adjustment" in row:
        bar = dict(bar, action=row["adjustment"]["action"])
    return dict(bar, trade_date=run["trade_date"], entity_id=row["entity_id"], as_of=run["as_of"],
                prior=row["prior"], turnover=row["turnover"], amount=row["amount"],
                snapshot_id=row["snapshot_id"])


def _industry_counts(run):
    """Count once from the original industry roster. Never borrow a concept's size."""
    context = run.get("context") or {}
    groups = (run.get("rotation_evidence") or {}).get("memberships", ())
    if not context.get("sector_sizes") and not groups:
        return {}
    close = parse_timestamp(run["trade_date"] + "T15:00:00+08:00")

    def applies(value):
        stamp = parse_timestamp(value).astimezone(CHINA)
        return stamp.date() == close.date() and stamp <= close

    # The importer has matched the industry's exact members to the same day's
    # master. A context may instead give the denominator by industry name.
    sizes = dict(context["sector_sizes"]) if context and applies(context["membership_at"]) else {}
    sizes.update({g["name"]: g["size"] for g in groups if g["kind"] == "industry" and applies(g["effective_at"])})
    if not sizes:
        return {}
    counts, rising, checked, sealed = Counter(), Counter(), Counter(), Counter()
    for row in run["rows"]:
        name = row["sector"]
        counts[name] += 1
        if name not in sizes:
            continue
        if _change(row["price"], row["prior"]) > 0:
            rising[name] += 1
        state = limit_result(row.get("bar", {}))
        if state is not None:
            checked[name] += 1
            sealed[name] += state == "收盘涨停"
    # Non-trading constituents have no daily direction. Counting one as flat
    # or dropping it from the denominator would both change the measure.
    excluded = set()
    if run.get("excluded"):
        _, master = json.loads(run["session_evidence"])
        for item in run["excluded"]:
            sector = master["securities"][item["entity_id"]].get("sector")
            if not sector or sector == "未知":
                return {}
            excluded.add(normalized_id(sector))
    names = Counter(normalized_id(name) for name in counts)
    return {name: ((rising[name], n), sealed[name] if checked[name] == n else None)
            for name, n in sizes.items()
            if n == counts[name] and name != "未知" and names[normalized_id(name)] == 1
            and normalized_id(name) not in excluded}


def _research_observations(market, decision):
    """Use only the documented close samples, never a net inferred from turnover."""
    day = market["trade_date"]
    earliest = parse_timestamp(day + "T15:10:00+08:00")

    def observed(key):
        packet = market.get(key)
        if not packet:
            return {}
        p = packet["payload"]
        if (p["upstream"] != "eastmoney" or not re.fullmatch("[a-f0-9]{64}", p["evidence_ref"])
                or not earliest <= parse_timestamp(packet["received_time"]) <= parse_timestamp(p["known_at"])
                <= parse_timestamp(decision)):
            return {}
        return p

    benchmark = [item for item in observed("context").get("indexes", ())
                 if item["name"] in SHANGHAI_COMPOSITE]
    if len(benchmark) == 1:
        index = (benchmark[0]["close"], benchmark[0]["prior"])
    else:
        index = None
    flows = {f["name"]: f["net_cny"] for f in observed("rotation").get("flows", ())
             if f["scope"] == "stock" and f["estimated"] is True and f["basis"] == "vendor-order-size-estimate"}
    return index, flows


def _research_window(history, samples, entity):
    """Samples are from the same verified run as each bar, newest first."""
    flows, closes, expected = [], [], None
    for bar, (index, net) in zip(reversed(history[-61:]), samples):
        day = bar["trade_date"]
        if len(flows) < 5:
            amount = net.get(entity)
            if amount is not None and bar.get("amount") is not None:
                _check(abs(Fraction(amount)) <= Decimal(bar["amount"]), "同股净额超出当日成交总额")
            flows.append((day, amount))
        if index is not None and expected is not None:
            _check(index[0] == expected, "上证综指前收与相邻交易日原件不符")
        closes.append((day, index[0] if index else None))
        expected = index[1] if index else None
        if bar.get("action", "none") != "none":
            break
    return dict(main_inflows=flows[::-1], shanghai_closes=closes[::-1])


def _research_basis(run, row, ref, ev):
    """Identify a uniform, action-free window without inventing split-adjusted volume."""
    adj = row.get("adjustment")
    if (not adj or adj["action"] != "none" or adj["trade_date"] != run["trade_date"]
            or not _visible(run, adj) or "adjustment" not in ev):
        return None
    origin = ref.get("quote_origin", {})
    quote = origin.get("origins", {}).get(row["entity_id"], origin)
    bar = ev.get("bar", {})
    # Dataset identity is private. The pool exposes only the window and the
    # measurements, never provider identifiers, upstreams or evidence paths.
    return (run["version"], row.get("quote_source", run["source"]), quote.get("upstream"),
            bar.get("source"), bar.get("payload", {}).get("upstream"), ev["source"],
            ev["adjustment"]["source"], adj["series"], Decimal(adj["factor"]))


def _pattern_fund(run, row, ev):
    """One closing receipt, keyed by its original decision snapshot, never by ticker alone."""
    packet = ev.get("pattern_inputs")
    if not packet or "main_inflow_cny" not in packet["payload"]["values"]:
        packet = ev.get("measurements", {}).get("main_inflow_cny")
    if not packet or not run.get("version"):
        return None
    p = packet["payload"]
    _check(packet["entity_id"] == p["entity_id"] == row["entity_id"]
           and p["trade_date"] == run["trade_date"] and p["batch_id"] == run["batch_id"],
           "逐日主力净额与原判证券、交易日或批次不符")
    # An authorised historical replay can have a much later receipt. It
    # cannot supply a newly reconstructed point-in-time three-day sum.
    if (_utc(packet["received_time"]) > _utc(p["known_at"])
            or not _visible(run, dict(packet, known_at=p["known_at"]))):
        return None
    basis = run["version"], packet["schema_version"], packet["source"], p["upstream"]
    return basis, p.get("values", p)["main_inflow_cny"]


def _bar_source(con, run_id, *, research=False, measurements=False, price_history=False, funds=None):
    """Get the identity from the frozen decision, including for old unnamed bars."""
    record = con.execute("SELECT frozen,digest FROM pool_batches WHERE run_id=?", (run_id,)).fetchone()
    _check(bool(record), "日线来源批次缺失")
    source, = _checked_runs(con, run_id)
    _read(con, run_id, source, *record)
    stocks = {}
    for row in source["rows"]:
        adj = row.get("adjustment")
        basis = {k: adj[k] for k in ("series", "action", "factor", "previous_trade_date")} if adj else None
        stocks[row["entity_id"]] = row.get("name"), row["snapshot_id"], basis
    if source.get("session_evidence"):
        _, master = json.loads(source["session_evidence"])
        _check(all(not name or master["securities"][entity]["name"] == name
                   for entity, (name, _, _) in stocks.items()), "历史判定名称与当时证券名册冲突")
    observations = None
    bases = {}
    lot_trades = set()
    native = price_history and any("bar" not in r and r.get("quote_source", source.get("source")) == "SZSE"
                                   for r in source["rows"])
    adjusted = measurements and any("adjustment" in r for r in source["rows"])
    if (research or adjusted or native or funds is not None) and source.get("frozen_inputs"):
        ref, data = json.loads(source["frozen_inputs"], parse_float=Decimal)
        if research:
            observations = _research_observations(data["market"], source["as_of"])
        if adjusted or native or funds is not None or observations and any(observations):
            snapshot = snapshotter(data["market"])
            quotes = {i["entity_id"]: i for i in data["observations"]}
            evidence = {i["entity_id"]: i for i in data["evidence"]}
            for row in source["rows"]:
                key = row["entity_id"]
                _check(snapshot(quotes[key], evidence[key], row.get("derived")) == row["snapshot_id"],
                       "历史资金或指数、量价与当日原判不符")
                if funds is not None and (fund := _pattern_fund(source, row, evidence[key])):
                    funds[row["snapshot_id"]] = fund
                if native and "bar" not in row and quotes[key]["source"] == "SZSE" and "raw_close" in quotes[key]:
                    # Recheck the original lots and cash, including on older
                    # archives. A provider name or a missing volume is insufficient.
                    original, _ = _exchange_close(quotes[key])
                    _check(original["entity_id"] == key and original["payload"]["trade_date"] == source["trade_date"],
                           "历史成交手数与日线证券或交易日不符")
                    lot_trades.add(key)
                if "adjustment" in row:
                    bases[key] = _research_basis(source, row, ref, evidence[key])
    return (source["mode"], source["trade_date"], _utc(source["as_of"]),
            _utc(source.get("verified_at", source["as_of"])), stocks, observations, source.get("authorization_until"),
            bases, lot_trades)


def prior_bars(con, run, row, *, limit=-1, sources=None, samples=None, access_at=None, bases=None,
               lot_dates=None, funds=None):
    """Take only the contiguous suffix matching the current identity and reference chain."""
    result = []
    # Share compact identity indexes within one closing batch or live scan.
    # Do not cache a complete archived batch for every historical date.
    if sources is None:
        sources = {}
    day, price, entity = run["trade_date"], row["prior"], row["entity_id"]
    through = _utc(run.get("verified_at", run["as_of"]))
    access = _utc(access_at) if access_at is not None else through
    adj = row.get("adjustment")
    records = con.execute("""SELECT trade_date,bar,run_id,as_of FROM pool_bars WHERE mode=? AND entity_id=?
                             AND trade_date<? AND as_of<=? ORDER BY trade_date DESC LIMIT ?""",
                          (run["mode"], entity, day, _utc(run["as_of"]), limit))
    for previous, frozen, run_id, as_of in records:
        if previous != _previous(day) or adj and previous != adj["previous_trade_date"]:
            break
        prior = json.loads(frozen)
        if Decimal(prior["close"]) != Decimal(price):
            break
        if run_id not in sources:
            sources[run_id] = _bar_source(con, run_id, research=samples is not None and len(result) < 60,
                                          measurements=bases is not None and len(bases) < 45,
                                          price_history=lot_dates is not None,
                                          funds=funds if len(result) < 2 else None)
        mode, date_key, stamp, verified_at, stocks, study, until, prior_bases, lot_trades = sources[run_id]
        _check((mode, date_key, stamp) == (run["mode"], previous, as_of)
               and (prior["entity_id"], prior["trade_date"], _utc(prior["as_of"])) == (entity, previous, as_of)
               and entity in stocks and stocks[entity][1] == prior["snapshot_id"], "历史行情与原判证券或快照不符")
        if (verified_at > through or not stocks[entity][0] or stocks[entity][0] != row.get("name")
                or mode == "daily" and (not until or _utc(until) <= access)):
            break
        # Pool bars are unadjusted. A declared action or an unexplained
        # factor jump starts a new window even when rounded prices match.
        previous_adj = stocks[entity][2]
        if basis_changed(adj, previous_adj):
            break
        if samples is not None and len(samples) < 61:
            samples.append(study or (None, {}))
        if bases is not None and len(bases) < 45:
            bases.append(prior_bases.get(entity))
        if lot_dates is not None and entity in lot_trades:
            lot_dates.add(previous)
        adj = previous_adj
        if mode == "daily":
            prior["authorization_until"] = _utc(until)
        result.append(prior)
        day, price = previous, prior["prior"]
    return list(reversed(result))


def _volume(run, row, history):
    """Bind the exact computed ratio to the prior five original decisions."""
    window = history[-6:]
    if len(window) != 6 or any(b.get("action", "none") != "none" for b in window):
        return None, None
    bars = _bars(window, row, run["trade_date"], parse_timestamp(run["as_of"]))
    ratio = observed_volume_ratio(bars)
    if not ratio or any(not b["volume"] for b in bars):
        return None, None
    with localcontext(Context(prec=34)):
        displayed = str(Decimal(ratio.numerator) / ratio.denominator)
    evidence = dict(value=displayed, first_date=window[0]["trade_date"],
                    history_digest=_fingerprint([b["snapshot_id"] for b in window[:-1]]))
    if run["mode"] == "daily":
        evidence["valid_until"] = min(b["authorization_until"] for b in window[:-1])
    return ratio, evidence


@contextmanager
def decision_history(db, now):
    """One read-only snapshot per batch. Recheck dependencies in the write transaction."""
    if db is None or not Path(db).exists() or not Path(db).stat().st_size:
        yield None
        return
    path = Path(db).absolute()
    _check(path.resolve() == path and "credentials" not in path.parts
           and not path.name.endswith(".owner.sqlite") and path.is_file() and path.stat().st_nlink == 1,
           "历史行情只从独立的业务库读取")
    with read_archive(path) as con:
        sources = {}

        def calculate(run, row, bar, supplied):
            history = prior_bars(con, run, row, sources=sources, limit=5, access_at=now)
            ratio, basis = _volume(run, row, history + [_bar(run, row, bar)])
            if basis is None:
                return supplied, None
            if supplied is not None:
                _check(type(supplied) in (int, Decimal) and supplied == ratio,
                       "实报量比与本股连续六日成交股数复算冲突")
            return ratio, {"volume_ratio": basis}

        yield calculate if _exists(con) else None


def _features(evidence, bar, session_row, row, cutoff):
    values = _pattern_values(evidence, bar, row["amount"])
    if "open" in bar and "auction_price" in values:
        _check(values["auction_price"] == Decimal(bar["open"]), "撮合开盘与日线开盘冲突")
    if "upper_limit" in bar and values.get("streak", 0) > 0:
        _check(Decimal(bar["close"]) == Decimal(bar["upper_limit"]), "连板依据与收盘限价冲突")
    if session_row:
        matched = session_row["auction"].get("matched")
        if matched and "open" in bar:
            _check(Decimal(matched["price"]) == Decimal(bar["open"]), "盘中撮合与日线开盘冲突")
        level = _board(row, session_row, cutoff)
        if level is not None:
            relay = session_row["relay"]
            # The session store already compared this amount with the auction
            # component. Full-day cash can include later after-hours activity.
            amount = Fraction(relay["amount_cny"])
            seal = Fraction(session_row["price"]) * relay["seal_shares"]
            _check(amount > 0 and Fraction(session_row["price"]) == Fraction(row["price"]),
                   "封板收盘与日线冲突")
            _check("seal_amount_cny" not in values or seal == values["seal_amount_cny"], "封单股数与金额冲突")
            for key, value in (("streak", level), ("breaks", relay["breaks"])):
                _check(values.setdefault(key, value) == value, "连板与十四条件的盘后证据冲突")
            values["closing_board"] = dict(seal=seal, ratio=seal / amount, streak=level)
    if "wash" in evidence:
        values["wash"] = evidence["wash"]["payload"]
    values["research"] = evidence.get("research", [])
    if session_row and session_row.get("kind") == "close" and session_row.get("price") and bar:
        _check(Decimal(session_row["price"]) == Decimal(bar["close"]), "封板行情与日线冲突")
    return values


def _daily_trend_funds(features, window, funds, scan):
    """Only use the three actual snapshots accepted by prior_bars, including today's."""
    if len(window) < 3 or features.get("scan_funds_missing"):
        return
    bars = window[-3:]
    samples = [funds.get(b["snapshot_id"]) for b in bars]
    if None in samples or len({basis for basis, _ in samples}) != 1:
        return
    amounts = [net for _, net in samples]
    for net, bar in zip(amounts, bars):
        if bar["amount"] is not None:
            _check(abs(Fraction(net)) <= Decimal(bar["amount"]), "逐日主力净额超出对应交易日成交额")
    if any(bar["amount"] is None for bar in bars):
        features["scan_funds_missing"] = True
        return
    for history in ((scan or {}).get("funds"), features.get("wash", {}).get("flow_history")):
        if history:
            _check(amounts == [f["main_net_cny"] for f in history[-3:]], "趋势与同批逐日主力净额冲突")
    with localcontext(Context(prec=544)):
        total = sum(Decimal(net) for net in amounts)
    _check(features.setdefault("main_inflow_3d_cny", total) == total, "逐日主力净额与三日净入汇总冲突")
    return amounts


def _wash_trend_funds(features, window, scan):
    """Reuse only the dated CNY receipts checked by wash_evidence, never its score."""
    proof = features["wash"]
    flows = proof["flow_history"][-3:]
    if "scan_funds_missing" in features:
        # A partial scan cannot borrow a second route to widen its scope.
        if flows and not features["scan_funds_missing"]:
            _check(all(a["main_net_cny"] == b["main_net_cny"] for a, b in zip(flows, scan["funds"])),
                   "洗盘与原始扫描逐日主力净额冲突")
        return
    if not flows:
        if window and window[-1]["amount"] is not None:
            features.setdefault("main_inflow_cny", proof["main_net_cny"])
        return
    # V6_BO analysis.js 535–544: today's positive flow cannot override
    # a non-positive three-day total. Missing cash is not a zero-flow day.
    if len(window) < 3 or any(b["amount"] is None for b in window[-3:]):
        features["scan_funds_missing"] = True
        return
    with localcontext(Context(prec=544)):
        features.setdefault("main_inflow_3d_cny", sum(Decimal(f["main_net_cny"]) for f in flows))


def _schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS pool_batches(
        run_id INTEGER PRIMARY KEY REFERENCES runs(id), frozen TEXT NOT NULL, digest TEXT NOT NULL)""")
    con.execute("""CREATE TABLE IF NOT EXISTS pool_bars(
        run_id INTEGER REFERENCES pool_batches(run_id) DEFERRABLE INITIALLY DEFERRED,
        mode TEXT,entity_id TEXT,trade_date TEXT,as_of TEXT,bar TEXT,
        PRIMARY KEY(mode,entity_id,trade_date))""")


def _proof(run, frozen, bars):
    return _fingerprint([run["mode"], run["batch_id"], run["trade_date"],
                         [r["snapshot_id"] for r in run["rows"]], frozen, sorted(bars)])


def capture_pools(con, run_id, run, session, instant):
    """All projections are stored in the same transaction as the source signal."""
    if not run.get("frozen_inputs"):
        return run
    try:
        _schema(con)
        ref, data = json.loads(run["frozen_inputs"], parse_float=Decimal)
        quotes = {q["entity_id"]: q for q in data["observations"]}
        evidence = {x["entity_id"]: x for x in data["evidence"]}
        readings = {r["entity_id"]: r for r in session["rows"]} if session else {}
        source = data["market"]
        study = _research_observations(source, run["as_of"])
        funds = {}
        for row in run["rows"]:
            key = row["entity_id"]
            if fund := _pattern_fund(run, row, evidence[key]):
                if not funds:
                    snapshot = snapshotter(source)
                _check(snapshot(quotes[key], evidence[key], row.get("derived")) == row["snapshot_id"],
                       "主力净额与本批原判快照不符")
                funds[row["snapshot_id"]] = fund
        industries = _industry_counts(run)
        auction = auction_evidence(run["rows"], evidence, readings, industries)
        frontier = prepare_frontier(source.get("frontier"), run)
        histories, samples, sources, movements = {}, {}, {}, {}
        watch_until = {}
        raw_scan = "raw_scan" in source.get("system_picks", {}).get("payload", {})
        candidates = source.get("momentum", {}).get("payload", {}).get("candidates")
        raw_tie = isinstance(candidates, dict) and "raw_scan" in candidates
        raw_preseal = "snapshots" in source.get("preseal", {}).get("payload", {})
        scan_inputs = _closing_facts(source, evidence, run)
        unavailable = False
        if "preseal" in source and run["mode"] == "daily":
            verified = reconcile_preseal(con, run, source["preseal"], available=bool(session))
            if verified is None:
                unavailable = True
                source = {k: v for k, v in source.items() if k != "preseal"}
            elif verified:
                session = dict(session, verified_preseal=verified)
        if "momentum" in source:
            _verify_intraday(con, run, source["momentum"], session)
        if session and ("momentum" in source or "auction" in source):
            if "auction" in source:
                verified = reconcile_screen(con, session, source["auction"], "opening", run["as_of"])
                if verified:
                    session = dict(session, frozen_opening=verified)
            if "momentum" in source:
                verified = reconcile_screen(con, session, source["momentum"], "momentum", run["as_of"])
                if verified:
                    session = dict(session, frozen_momentum=verified)
        indexes = set()
        rows, receipts, details, bars = [], [], [], []
        cutoff = parse_timestamp(run["as_of"])
        ranks = QuantRanks()
        quant_priors = {}
        for row in run["rows"]:
            entity = row["entity_id"]
            ev = evidence[entity]
            if "relay_review" in ev:
                receipts.append(ev["relay_review"])
            bar = _bar_for(row, quotes[entity])
            current = _bar(run, row, bar)
            comparisons = [study] if study[0] or study[1] else None
            bases = [_research_basis(run, row, ref, ev)]
            # _bar_for decoded the original before this point. Keep the
            # verified dates separate from submitted and stored bar fields.
            lot_dates = set()
            if current and "bar" not in row and quotes[entity]["source"] == "SZSE":
                lot_dates.add(run["trade_date"])
            window = prior_bars(con, run, row, sources=sources, samples=comparisons, bases=bases,
                                lot_dates=lot_dates, funds=funds or None, access_at=instant) + [current] if current else []
            if run["mode"] == "daily" and run.get("authorization_until") and window:
                # A next-session observation must not outlive the daily
                # evidence that produced the pool membership.
                watch_until[entity] = min([_utc(run["authorization_until"])] +
                                          [b["authorization_until"] for b in window[:-1]])
            if "derived" in row:
                _, proof = _volume(run, row, window)
                _check(proof is not None and row["derived"] == {"volume_ratio": proof},
                       "日线判定后量比原件已变化，暂停留档")
            if (raw_scan or raw_preseal or "relay_review" in ev
                    or any(k in source for k in ("reserve", "auction", "momentum", "relay"))):
                histories[entity] = window[-95:] if raw_scan or raw_tie else window[-61:]
            if current:
                record = (run["mode"], entity, run["trade_date"], _utc(run["as_of"]), _canonical(current))
                con.execute("INSERT INTO pool_bars VALUES(?,?,?,?,?,?)", (run_id, *record))
                bars.append(list(record))
            reading = readings.get(entity)
            features = _features(ev, bar, reading, row, cutoff)
            board = (reading or {}).get("relay") or {}
            if board.get("confirmed_close") and (conflict := _relay_conflict(run, entity, board["streak"], window)):
                if ("relay" in source or "relay_review" in ev
                        or "streak" in ev.get("pattern_inputs", {}).get("payload", {}).get("values", {})
                        or any(p["payload"]["field"] == "limit_streak" for p in features["research"])):
                    raise ValueError(conflict)
                # Only change the projection shared with the closing review. The
                # original tape, price, seal and breaks remain independently valid.
                reading["_streak_conflict"] = conflict
                reading["relay"] = dict(board, streak=None, previous_streak=None, sector_streak=None)
                features.pop("streak", None)
                features.pop("closing_board", None)
            if raw_scan:
                measured = (closing_funds(row, scan_inputs[entity], window, run["trade_date"], cutoff)
                            if entity in scan_inputs else {})
                features["scan_funds_missing"] = not measured
                for field, value in measured.items():
                    _check(Decimal(features.setdefault(field, value)) == value, "原始扫描与同股净入汇总或流通市值冲突")
            width, limits = industries.get(row["sector"], (None, None))
            if limits is not None:
                # This is a price count, never an order book or an industry index.
                reported = features.setdefault("sector_limit_count", limits)
                features["industry_limits"] = (limits, width[1])
                if reported != limits:
                    features["sector_count_conflict"] = True
            if "derived" not in row:
                volume = ev.get("volume_ratio")
                if volume is None and "volume_ratio" in row.get("measurements", {}):
                    volume = Decimal(row["measurements"]["volume_ratio"]["value"])
                if volume is not None:
                    features["observed_volume_ratio"] = volume
            movements[entity] = closing_move(row, window, features.get("float_cap_cny"), ev)
            if "quant_prior" in features:
                quant_priors[entity] = features["quant_prior"]
            for proof in features["research"]:
                item = proof["payload"]
                if item["field"] == "daily_return_pct":
                    actual = (Fraction(row["price"]) / Fraction(row["prior"]) - 1) * 100
                    _check(actual == item["value"], "研究涨幅与适用前收冲突")
            time = dict(as_of=run["as_of"], trade_date=run["trade_date"])
            if "wash" in features:
                features["wash_fact"] = wash_evidence(row, window, features, **time)
                _wash_trend_funds(features, window, scan_inputs.get(entity))
            flow_days = None
            if funds and current and current["snapshot_id"] in funds:
                flow_days = _daily_trend_funds(features, window, funds, scan_inputs.get(entity))
            scan_flows = (scan_inputs[entity]["funds"] if raw_scan and not features["scan_funds_missing"]
                          else None)
            comparison = _research_window(window, comparisons, entity) if comparisons else {}
            patterns = analyze_patterns(row, window, features, session_row=reading, ranks=ranks, lot_dates=lot_dates,
                                        industry_counts=width, **comparison, **time)
            rows.append(row | {"patterns": patterns})
            details.append(dict(signal_id=row["signal_id"], snapshot_id=row["snapshot_id"],
                                history_count=len(window), first_date=window[0]["trade_date"] if window else None,
                                history_digest=_fingerprint([v["snapshot_id"] for v in window]),
                                patterns=patterns, scan=scan_prefilter(row, window, features, **time)))
            if study_record := short_observations(row, window, bases, features, width, run, cutoff, ev, ref,
                                                  auction=auction, flow_days=flow_days, scan_flows=scan_flows):
                details[-1]["short_research"] = study_record
            if extended := extended_observations(features["research"], run["trade_date"], cutoff):
                details[-1]["extended"] = extended
            sample = []
            if len(window) >= 21 or "adjustment" in row:
                if len(window) < 21:
                    observed = dict(reason="同股同口径连续日线不足 21 个交易日。")
                elif None in bases[:21] or len(set(bases[:21])) != 1:
                    observed = dict(reason="量价来源或复权依据不齐、口径变化或存在权益事件，暂停比较。")
                else:
                    sample = _bars(window[-21:], row, run["trade_date"], cutoff)
                    observed = public_observations(sample)
                details[-1]["research_values"] = observed
            details[-1]["candidate_values"] = candidate_measures.stock(
                sample, comparison, row, indexes, funds.get(row["snapshot_id"]))
            if reading and reading.get("intraday_signals"):
                details[-1]["intraday_signals"] = reading["intraday_signals"]
            if "wash_fact" in features:
                details[-1]["wash"] = features["wash_fact"]
            if "wash_pool" in source:
                samples[entity] = window[-120:], features
            if frontier:
                details[-1]["frontier"] = frontier_row(frontier, row, window, details[-1]["scan"])
                model = details[-1]["frontier"].get("全市场扫描", {})
                if model.get("state") == "calculated":
                    for fact in patterns:
                        if fact["group"] == "趋势" and fact["name"] == "稳态上行" and fact["hit"]:
                            fact["zt_pct"] = model["predicted_pct"]
                            fact["reasons"].append(f"同日模型封板频率 {fact['zt_pct']}%，仅作同连涨天数排序")
        scored = run | {"rows": rows}
        scope = scored
        if "auction" in source or "relay" in source:
            scope = scored | {"_closing_caps": _closing_caps(rows, evidence)}
        if "relay" in source:
            scan_at = parse_timestamp(source["relay"]["source_time"])
            scope["_relay_turnovers"] = _relay_turnovers(rows, evidence, quotes, scan_at)
        relay = prepare_relay(scope, source["relay"], session=session, histories=histories) if "relay" in source else None
        ranks.finish(scored, relay)
        wash, annotations, journal = wash_pool_projection(
            scored, source.get("wash_pool"), member=_member, samples=samples,
            previous=_wash_previous(con, run) if "wash_pool" in source else None)
        stops = holds = None
        if run["mode"] == "daily":
            from .events import event_holds
            stops = unresolved_stops(con, run, cutoff)
            holds = event_holds(con, run["as_of"], decision_run_id=run_id)
        pools, guarded = project_pools(
            scope, session=session, relay_reviews=receipts, market=source, stops=stops, holds=holds,
            wash=(wash, annotations), prepared_relay=relay, quant_priors=quant_priors,
            frontier=frontier, histories=histories, with_guards=True,
            previous_day=_prior_day(con, run, source.get("shortline")))
        # Review and study share these original patterns. Apply exactly the
        # same decision-time veto, never a later resolution or an advisory hold.
        if guarded:
            for detail in details:
                verdict = guarded.get(detail["signal_id"])
                if verdict and "short_research" in detail:
                    detail["short_research"] = dict(days=0, facts=[], paused=True)
                if verdict and verdict[0] == "blocked":
                    block_playbooks(detail["patterns"], "、".join(verdict[1]))
        if unavailable:
            preseal = next(p for p in pools if p["name"] == "封板前哨")
            preseal.update(state="missing", reason="原盘中扫描未齐或已过授权窗口，不能事后覆盖")
        merge_movements(scored, pools, movements)
        pools = frontier_pools(frontier, run, details, pools)
        document = dict(version=_POOL_VERSION, as_of=run["as_of"], rows=details, pools=pools,
                        session_at=session["as_of"] if session else None)
        document["candidate_market"] = candidate_measures.finish(run, details, indexes)
        if journal is not None:
            document["wash_journal"] = journal
        frozen = _canonical(document)
        con.execute("INSERT INTO pool_batches VALUES(?,?,?)", (run_id, frozen, _proof(run, frozen, bars)))
        # Pass actual memberships to the review in this transaction only.
        # A stand-alone research hit or an incomplete roster cannot add a stock.
        for pool in pools:
            if pool["name"] not in ("趋势轨道", "蓄势池") or pool["state"] not in ("ready", "partial"):
                continue
            for member in pool["members"]:
                entity = member["entity_id"]
                if entity in watch_until:
                    entry = scored.setdefault("trend_members", {}).setdefault(
                        entity, dict(until=watch_until[entity], pools=[]))
                    entry["pools"].append(pool["name"])
        return scored
    except (ArithmeticError, KeyError, TypeError, AttributeError, RecursionError) as exc:
        raise ValueError("选股原件或时序字段不符，批次未写入") from exc


def _exists(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='pool_batches'").fetchone()


def _read(con, run_id, run, frozen, digest):
    bars = [list(b) for b in con.execute(
        "SELECT mode,entity_id,trade_date,as_of,bar FROM pool_bars WHERE run_id=?", (run_id,))]
    _check(_proof(run, frozen, bars) == digest, "选股原件与日线留档不符")
    return json.loads(frozen)


def require_close_pools(con, run_id, run):
    """A scheduled close always writes a pool batch, even with zero members."""
    batch = _exists(con) and con.execute(
        "SELECT frozen,digest FROM pool_batches WHERE run_id=?", (run_id,)).fetchone()
    _check(batch, "缺少本批收盘选股池留档")
    _read(con, run_id, run, *batch)


def check_pools(con, only=None):
    if _exists(con):
        for key, run, frozen, digest in con.execute(
                """SELECT r.id,r.frozen,p.frozen,p.digest FROM runs r JOIN pool_batches p ON p.run_id=r.id
                   WHERE ? IS NULL OR r.id=?""", (only, only)):
            _read(con, key, json.loads(run), frozen, digest)


def public_pools(db, now, demo, signal, snapshot):
    if not db.exists():
        return None
    with _transaction(db, now) as (con, instant):
        if not _exists(con):
            return None
        for key, original, frozen, digest in con.execute(
                """SELECT r.id,r.frozen,p.frozen,p.digest FROM signals s JOIN runs r ON r.id=s.run_id
                   JOIN pool_batches p ON p.run_id=r.id WHERE s.signal_id=? AND (r.mode='synthetic')=?
                   AND r.as_of<=?""", (signal, demo, instant)):
            run = json.loads(original)
            if any(r["signal_id"] == signal and r["snapshot_id"] == snapshot for r in run["rows"]):
                view = _read(con, key, run, frozen, digest)
                if (journal := view.pop("wash_journal", None)) is not None:
                    view["wash_digest"] = journal["digest"]
                return view
    return None
