"""Shared owner declarations, price crossings and portfolio valuation. Read-only storage access."""

from decimal import Decimal, ROUND_HALF_UP, localcontext
import json

from contracts.observation import parse_timestamp
from tools.verify_daily import normalized_id
from .facts import _check, _fingerprint

_FIELDS = {"change_id", "signal_id", "mode", "entity_id", "name", "confirmed", "effective_at", "known_at"}
_PARTS = {"watch", "position"}


def _present(con):
    names = con.execute("""SELECT name FROM sqlite_master WHERE type='table'
                           AND name IN ('tracking_changes','tracking_alerts')""").fetchall()
    _check(len(names) != 1, "跟踪记录或提醒表缺失")
    return bool(names)


def _money(value):
    if value is None:
        return
    _check(type(value) in (Decimal, int), "金额须用人民币元数字或留空")
    number = Decimal(value)
    _check(number.is_finite() and number >= 0 and abs(number.as_tuple().exponent) <= 256
           and number.adjusted() <= 256, "金额无效或超出可核算范围")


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
        _check(isinstance(watch, dict) and watch.keys() == {"active", "above", "below"}
               and type(watch["active"]) is bool, "关注或价格提醒字段不符")
        high, low = watch["above"], watch["below"]
        for level in (high, low):
            _money(level)
            _check(level is None or watch["active"] and level > 0, "未关注或提醒价无效")
        _check(high is None or low is None or high > low, "上穿价须高于下穿价")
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
                if pos["quantity"] is None or pos["status"] != "held" or pos.get("unmatched_name"):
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
