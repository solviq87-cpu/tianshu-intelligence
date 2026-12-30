"""Shared owner declarations, price crossings and portfolio valuation. Read-only storage access."""

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
from fractions import Fraction
import json

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, normalized_id
from .facts import _check, _fingerprint, _text, _utc
from .journal import _checked_runs

_FIELDS = {"change_id", "signal_id", "mode", "entity_id", "name", "confirmed", "effective_at", "known_at"}
_PARTS = {"watch", "position"}


def _present(con):
    names = con.execute("""SELECT name FROM sqlite_master WHERE type='table'
                           AND name IN ('tracking_changes','tracking_alerts')""").fetchall()
    _check(len(names) != 1, "跟踪记录或提醒表缺失")
    return bool(names)


def _state(changes, at, name=None):
    """Independent revisions allow unwatching without discarding a holding."""
    state = {}
    for data in changes:
        if data["recorded_at"] <= at:
            for part in _PARTS.intersection(data):
                state[part] = data
    # Select the latest revision of each part before checking the name.
    # Filtering the history first could revive an old price alert after removal.
    if name is not None:
        return {part: data for part, data in state.items() if data["name"] == name}
    return state


def _active(state):
    if state.get("watch", {}).get("watch", {}).get("active"):
        return state["watch"]
    pos = state.get("position")
    if pos and pos["position"]["status"] != "closed":
        return pos
    return None


def _quotes(con):
    # Point to the original frozen value, never a separately supplied price.
    return {(run["mode"], row["signal_id"]): (run, row)
            for run in _checked_runs(con) for row in run["rows"]}


def _basis_changes(quotes):
    """Index disclosed actions and contradictions by security, never by price movement."""
    changes, prior = {}, {}
    # The journal yields newest first. Only compare identified neighbouring closes.
    for run, row in reversed(quotes.values()):
        key = run["mode"], row["entity_id"]
        adj = row.get("adjustment")
        old = prior.get(key)
        prior[key] = run["trade_date"], row
        if not adj:
            continue
        changed = adj["action"] != "none"
        if old and adj["previous_trade_date"] == old[0]:
            prev = old[1].get("adjustment")
            changed |= Fraction(row["prior"]) != Fraction(old[1]["price"])
            if prev and adj["series"] == prev["series"]:
                changed |= Fraction(adj["factor"]) != Fraction(prev["factor"])
        if changed:
            changes.setdefault(key, []).append((run["trade_date"], _utc(run["as_of"])))
    return changes


def _pending_basis(change, quotes, changes, cutoff):
    events = changes.get((change["mode"], change["entity_id"]))
    if not events:
        return None
    anchor = quotes[change["mode"], change["signal_id"]][0]["trade_date"]
    effective = parse_timestamp(change["effective_at"]).astimezone(CHINA).date().isoformat()
    return next((day for day, known in reversed(events)
                 if known <= cutoff and min(anchor, effective) < day), None)


def _money(value):
    if value is None:
        return
    _check(type(value) in (Decimal, int), "金额须用人民币元数字或留空")
    number = Decimal(value)
    _check(number.is_finite() and number >= 0 and abs(number.as_tuple().exponent) <= 256
           and number.adjusted() <= 256, "金额无效或超出可核算范围")


def validate_reentry(policy, at: datetime):
    """Require a dated measurement and explicit parameters. Never supply defaults."""
    _check(isinstance(policy, dict) and policy.keys() == {
        "version", "evidence_ref", "measured_at", "cooldown_seconds", "hysteresis_cny"}
        and _text(policy["version"]) and _text(policy["evidence_ref"])
        and at.utcoffset() is not None and parse_timestamp(policy["measured_at"]) <= at,
        "重入规则缺少当时已知的版本或实测依据")
    seconds, band = policy["cooldown_seconds"], policy["hysteresis_cny"]
    _money(band)
    _check(type(seconds) is int and 0 < seconds < 2 ** 53 and band is not None and band > 0,
           "须明确实测冷却秒数与正值迟滞价差（元）")


def reentry_ready(policy, direction, threshold, previous_at, reset_price, current_at):
    """After validation, require both elapsed time and a witnessed opposite move."""
    if policy is None or reset_price is None:
        return False
    _check(direction in ("above", "below") and previous_at.utcoffset() is not None
           and current_at.utcoffset() is not None, "重入方向或时区不符")
    elapsed = current_at.astimezone(timezone.utc) - previous_at.astimezone(timezone.utc)
    if elapsed.days * 86400 + elapsed.seconds < policy["cooldown_seconds"]:
        return False
    # Compare exact units even when the ambient decimal precision is low.
    move = Fraction(Decimal(threshold)) - Fraction(Decimal(reset_price))
    return (move if direction == "above" else -move) >= Fraction(policy["hysteresis_cny"])


def _validate(data, now, *, by_date=False):
    key = "trade_date" if by_date else "signal_id"
    fields = (_FIELDS - {"signal_id"}) | {key}
    _check(isinstance(data, dict) and fields < data.keys() <= fields | _PARTS
           and data["confirmed"] is True and data["mode"] in ("daily", "historical", "synthetic"),
           "须由本人确认跟踪变更，不接受账户或交易字段")
    for field in ("change_id", key, "entity_id", "name"):
        normalized_id(data[field])
    _check(parse_timestamp(data["effective_at"]) <= parse_timestamp(data["known_at"]) <= now,
           "生效、获知或当前时刻不符")
    if "watch" in data:
        watch = data["watch"]
        _check(isinstance(watch, dict) and watch.keys() - {"reentry"} == {"active", "above", "below"}
               and type(watch["active"]) is bool, "关注或价格提醒字段不符")
        high, low = watch["above"], watch["below"]
        for level in (high, low):
            _money(level)
            _check(level is None or watch["active"] and level > 0, "未关注或提醒价无效")
        _check(high is None or low is None or high > low, "上穿价须高于下穿价")
        if "reentry" in watch:
            _check(watch["active"] and (high is not None or low is not None),
                   "没有有效价格提醒，不能设置重入规则")
            validate_reentry(watch["reentry"], parse_timestamp(data["effective_at"]))
    if "position" in data:
        pos = data["position"]
        _check(isinstance(pos, dict) and pos.keys() == {"cost", "quantity", "status", "sellable"}
               and pos["status"] in ("held", "closed", "unknown"), "持仓申报字段或状态无效")
        _money(pos["cost"])
        qty, available = pos["quantity"], pos["sellable"]
        _check(all(x is None or type(x) is int and 0 <= x < 2 ** 53 for x in (qty, available))
               and (available is None or qty is not None and available <= qty)
               and (pos["status"] == "closed") == (qty == 0),
               "数量、可卖量与申报状态冲突，股数须为非负整数或留空")


def _declarations(con, *, daily=False):
    scope = " WHERE mode='daily'" if daily else ""
    for mode, key, signal, at, raw, digest in con.execute("SELECT * FROM tracking_changes" + scope + " ORDER BY rowid"):
        _check(digest == _fingerprint([at, raw]), "跟踪申报内容或留档时间已改变")
        data = json.loads(raw, parse_float=Decimal)
        _validate(data, parse_timestamp(at))
        _check((mode, key, signal) == (data["mode"], data["change_id"], data["signal_id"]),
               "跟踪记录与原始申报不一致")
        yield data | {"recorded_at": at}, digest


def crossings(watch, old, row):
    before, after = Decimal(old["price"]), Decimal(row["price"])
    high, low = watch["above"], watch["below"]
    if high is not None and before < high <= after:
        yield "above", f"上穿 {high} 元"
    if low is not None and before > low >= after:
        yield "below", f"下穿 {low} 元"


def _percent(num, den):
    return str((num * 100 / den).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _values(items):
    with localcontext() as context:
        context.prec = 1060
        for mode in {item["mode"] for item in items}:
            held = [r for r in items if r["mode"] == mode and r["position"]
                    and r["position"]["status"] != "closed"]
            for item in held:
                pos = item["position"]
                if (pos["quantity"] is None or pos["status"] != "held"
                        or pos.get("unmatched_name") or pos.get("basis_change")):
                    continue
                price = Decimal(item["price"])
                item["market_value"] = str(price * pos["quantity"])
                if pos["cost"] is not None:
                    cost = Decimal(pos["cost"])
                    item["pnl"] = str((price - cost) * pos["quantity"])
                    if cost:
                        item["pnl_pct"] = _percent(price - cost, cost)
            # A partial or mixed-date portfolio cannot provide a denominator.
            if len({r["trade_date"] for r in held}) != 1 or any(r["market_value"] is None for r in held):
                continue
            total = sum(Decimal(r["market_value"]) for r in held)
            for item in held:
                item["weight_pct"] = _percent(Decimal(item["market_value"]), total)
