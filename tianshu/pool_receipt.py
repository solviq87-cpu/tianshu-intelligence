"""Read-only views of complete, already licensed market receipts.

The importer must bind each archive to its authorised source, original order,
roster and coverage audit before calling these functions. Counts and references
can disprove a match, never establish provenance by themselves.
"""

from collections import defaultdict

from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import STOCK
from .daily_patterns import _count, _positive
from .facts import _bound_payload, _check, complete_traded_scope


MARKET_FIELDS = ("mode", "universe_count", "observed_count", "current_seals")


def _member(row, reasons):
    # A research hit has no lifecycle or notification authority by itself.
    # Stateful projections can attach their own, independently verified state.
    return dict(entity_id=row["entity_id"], signal_id=row["signal_id"], status=row["status"],
                formal=False, active=False,
                reasons=list(reasons) + (row["reasons"] if row["status"] != "eligible" else []))


def sequence(group):
    """A reported zero is different from an absent list or a truncated export."""
    if group is None:
        return None
    _check(isinstance(group, dict) and group.keys() == {"count", "items"}
           and isinstance(group["items"], list), "缺少原始名单和公示数量")
    size = _count(group["count"])
    _check(size is not None and size >= len(group["items"]), "原始名单超过公示数量")
    return group["items"] if size == len(group["items"]) else None


def identities(items):
    _check(all(isinstance(key, str) and STOCK.fullmatch(key) for key in items)
           and len(set(items)) == len(items), "证券身份重复或不符")
    return set(items)


def market_receipt(run, packet, fields, *, require_breadth=False):
    validate_observation(packet)
    if packet["quality"] != "available":
        return None
    close = parse_timestamp(run["trade_date"] + "T15:00:00+08:00")
    cutoff = parse_timestamp(run["as_of"])
    verified = parse_timestamp(run.get("verified_at", run["as_of"]))
    replay = run["mode"] == "historical" and "verified_at" in run
    data = _bound_payload(packet, run, "CN:market:A", (*MARKET_FIELDS, *fields),
                          close, verified, cutoff, replay)
    _check(data["mode"] == run["mode"], "原件与批次用途冲突")
    observed, universe = _count(data["observed_count"]), _count(data["universe_count"])
    sealed = sequence(data["current_seals"])
    if sealed is None or None in (observed, universe):
        return None
    _check(max(len(run["rows"]), observed) <= universe and universe > 0, "全市场原始覆盖数量冲突")
    if observed != len(run["rows"]):
        return None
    if run.get("breadth") or run.get("excluded") or require_breadth:
        if not complete_traded_scope(run) or run["breadth"]["universe_size"] != universe:
            return None
    elif universe != observed:
        return None
    rows = {r["entity_id"]: r for r in run["rows"]}
    upper = identities(sealed)
    _check(len(rows) == observed and upper <= rows.keys(), "同批证券重复或封板名册不符")
    for key, row in rows.items():
        limit = _positive((row.get("bar") or {}).get("upper_limit"))
        if limit is not None:
            _check((_positive(row["price"]) == limit) == (key in upper), "涨停池与本批收盘限价冲突")
    return data, rows, upper


def closing_float_cap(run, row, at):
    """Only for the closing scan. Never backfill an opening or intraday fact."""
    if "_closing_caps" in run:
        proof = run["_closing_caps"].get(row["snapshot_id"])
        return _positive(proof[1]) if proof and proof[0] <= at else None
    # Standalone projections only have the supplied bar, without raw envelopes.
    bar = row.get("bar") or {}
    if any(parse_timestamp(bar[k]) > at for k in ("source_time", "received_time", "known_at") if k in bar):
        return None
    return _positive(bar.get("float_cap_cny"))


def sector_roles(records):
    """Return only roles invariant to the ordering of equal observations.

    V6_BO 9afcee50, server.js 20351–63 defines the rank keys. Architecture
    p16 requires ambiguity to stay unknown even with an ordered receipt.
    """
    groups, result = defaultdict(list), {}
    for key, name, height, amount in records:
        _check(type(height) is int and height > 0 and amount and name and name != "未知", "封板梯队缺少原始依据")
        groups[name].append((key, height, amount))
    for group in groups.values():
        # Tied keys can occupy each other's slots. The middle role uses
        # amount alone, so even two different heights can share that tie.
        ranks = sorted((r[1:] for r in group), reverse=True)
        options = defaultdict(set)
        options[ranks[0]].add("龙头")
        has_deputy = len(ranks) > 1 and ranks[1][0] >= 2
        if has_deputy:
            options[ranks[1]].add("龙二")
        rest = ranks[2 if has_deputy else 1:]
        highest = max((amount for _, amount in rest), default=None)
        tied = sum(amount == highest for _, amount in rest) > 1
        for pair in rest:
            if pair[1] == highest:
                options[pair].add("中军")
            if pair[1] != highest or tied:
                options[pair].add("跟风")
        for key, height, amount in group:
            choices = options[height, amount]
            role = next(iter(choices)) if len(choices) == 1 else None
            result[key] = role, height, len(group)
    return result


def missing(name, run, reason):
    return {name: ([], len(run["rows"]))}, {name: dict(reason=reason)}


def reviewed_members(results, frozen, live):
    """A separate close verdict cannot clear a veto on the original screen."""
    if not frozen:
        return results
    hits = {hit["entity_id"]: hit for hit in frozen["entries"]}
    checked = []
    for row, why in results:
        key = row["entity_id"]
        assessment = hits.get(key, {}).get("decision", {})
        veto = frozen.get("veto", {}).get(key, [])
        status, reasons = row["status"], row["reasons"]
        if status != "blocked":
            if veto or assessment.get("status") == "blocked":
                status, reasons = "blocked", veto or assessment["reasons"]
            elif key in hits:
                reading = live.get(key, {})
                linked = {e["signal_id"] for e in reading.get("screens", [])
                          if "signal_id" in e and e["phase"] == frozen["phase"] and e["name"] == frozen["name"]}
                change = next((s for s in reading.get("intraday_signals", []) if s["signal_id"] in linked), None)
                if change and change["state"] in ("风险撤回", "已撤回", "收盘撤回", "收盘更正"):
                    status, reasons = "blocked", [change["state"], *change["reasons"]]
                elif assessment.get("status") != "eligible":
                    status, reasons = "observe", assessment.get("reasons") or ["缺盘中即时确认依据"]
                elif not change or change["state"] != "收盘确认":
                    status, reasons = "observe", change["reasons"] if change else ["未取得同一信号的收盘确认"]
        checked.append((dict(row, status=status, reasons=reasons), why))
    return checked


def projection(name, results, member, reason, **facts):
    """Apply preserved risk status only after ranking. No filling vacated slots."""
    members, inactive = [], []
    for row, why in results:
        item = member(row, why)
        item.update(formal=False, active=row["status"] == "eligible")
        (inactive if row["status"] == "blocked" else members).append(item)
    return {name: (members, 0)}, {name: dict(reason=reason, inactive=inactive, **facts)}
