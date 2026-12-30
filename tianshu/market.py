"""Point-in-time breadth, sector and quotation facts. No market-data client."""
from collections import defaultdict
from decimal import Decimal, Context, localcontext
from fractions import Fraction

from contracts.observation import parse_timestamp
from tools.verify_daily import normalized_id


def _positive(value, *, zero=False):
    if type(value) not in (int, Decimal):
        raise ValueError("行情与市值须为明确单位的数值")
    x = Decimal(value)
    if (not x.is_finite() or x < 0 or not zero and not x
            or abs(x.as_tuple().exponent) > 256 or x.adjusted() > 256):
        raise ValueError("行情与市值超出可用范围")
    return value


def daily_bar(payload, price, amount, native):
    """Verify the unadjusted bar against the already validated close."""
    if (payload["price_basis"], payload["currency"], payload["volume_unit"]) != ("unadjusted", "CNY", "share"):
        raise ValueError("日线须为不复权人民币元与股")
    o, h, low, c = (_positive(payload[k]) for k in ("open", "high", "low", "close"))
    volume = payload["volume"]
    if (price != c or not low <= min(o, c) <= max(o, c) <= h
            or type(volume) is not int or not 0 < volume < 2**53):
        raise ValueError("日线高低、成交股数或收盘与核价不符")
    if amount is not None and not Fraction(low)*volume <= amount <= Fraction(h)*volume:
        raise ValueError("成交股数与同口径高低价、成交额不相容")
    bar = {key: str(payload[key]) for key in ("open", "high", "low", "close", "volume")}
    for key in ("upper_limit", "lower_limit", "total_cap_cny", "float_cap_cny", "limit_pct"):
        if key in payload:
            bar[key] = str(_positive(payload[key]))
    if (("upper_limit" in bar and Decimal(bar["upper_limit"]) < h)
            or ("lower_limit" in bar and Decimal(bar["lower_limit"]) > low)
            or ("float_cap_cny" in bar and "total_cap_cny" in bar
                and Decimal(bar["float_cap_cny"]) > Decimal(bar["total_cap_cny"]))):
        raise ValueError("涨跌停价或总市值与流通市值冲突")
    for k, v in native.items():
        if v is not None and k in bar and Decimal(v) != Decimal(bar[k]):
            raise ValueError("附加日线与原表冲突")
    return native | bar


def _percent(fraction):
    with localcontext(Context(prec=34)):
        return f"{Decimal(fraction.numerator)*100/fraction.denominator:+.2f}"


def _change(price, prior):
    return Fraction(Decimal(price)) / Fraction(Decimal(prior)) - 1


def context_evidence(payload, sector_counts, close_time):
    """Validate a frozen sector denominator and index comparison if provided."""
    sectors = payload["sector_sizes"]
    if not isinstance(sectors, dict) or not isinstance(payload["indexes"], list):
        raise ValueError("缺少板块范围或指数对照")
    if parse_timestamp(payload["membership_at"]) > close_time:
        raise ValueError("禁止用未来板块成分")
    for name, count in sectors.items():
        if (name not in sector_counts or type(count) is not int
                or not sector_counts[name] <= count < 2**53):
            raise ValueError("板块成分范围与本批冲突")
    seen, indexes = set(), []
    for item in payload["indexes"]:
        if not isinstance(item, dict) or item.keys() != {"name", "close", "prior", "amount_cny"}:
            raise ValueError("指数对照字段不符")
        key = normalized_id(item["name"])
        if key in seen:
            raise ValueError("指数对照重复")
        seen.add(key)
        close, prior = _positive(item["close"]), _positive(item["prior"])
        amount = item["amount_cny"]
        indexes.append(dict(name=item["name"], close=str(close), prior=str(prior),
                            amount=None if amount is None else str(_positive(amount, zero=True)),
                            pct=_percent(_change(close, prior))))
    if not sectors and not indexes:
        raise ValueError("空市场对照不可入档")
    return dict(sector_sizes=sectors, indexes=indexes, membership_at=payload["membership_at"])


def _summary(rows):
    changes = [_change(r["price"], r["prior"]) for r in rows]
    amounts = [Decimal(r["amount"]) for r in rows if r["amount"] is not None]
    bars = [r.get("bar", {}) for r in rows]
    limits = [b for b in bars if b.get("upper_limit")]
    lower = [b for b in bars if b.get("lower_limit")]
    sealed = sum(Decimal(b["close"]) == Decimal(b["upper_limit"]) for b in limits)
    opened = sum(Decimal(b["high"]) == Decimal(b["upper_limit"]) for b in limits) - sealed
    down_limit = sum(Decimal(b["close"]) == Decimal(b["lower_limit"]) for b in lower)
    best = max(changes)
    leader = None
    if len(changes) > 1 and changes.count(best) == 1 and best > 0:
        leader = rows[changes.index(best)]["entity_id"]
    with localcontext(Context(prec=544)):
        total = str(sum(amounts)) if len(amounts) == len(rows) else None
    return dict(count=len(rows), up=sum(v > 0 for v in changes), down=sum(v < 0 for v in changes),
                flat=changes.count(0), mean_pct=_percent(sum(changes)/len(changes)),
                leader=leader, amount=total, amount_count=len(amounts),
                limit_count=len(limits), lower_count=len(lower),
                sealed=sealed if limits else None, opened=opened if limits else None,
                down_limit=down_limit if lower else None,
                eligible=sum(r["status"] == "eligible" for r in rows),
                observed=sum(r["status"] == "observe" for r in rows),
                blocked=sum(r["status"] == "blocked" for r in rows))


def overview(run):
    """Results refer only to the actual partition. Never extrapolate market leadership."""
    sectors = defaultdict(list)
    for row in run["rows"]:
        sectors[row["sector"]].append(row)
    summary = _summary(run["rows"])
    mean = sum(_change(r["price"], r["prior"]) for r in run["rows"]) / len(run["rows"])
    sizes = run.get("context", {}).get("sector_sizes", {})
    groups = []
    for name, rows in sectors.items():
        group = _summary(rows)
        strength = sum(_change(r["price"], r["prior"]) for r in rows) / len(rows) - mean
        group.update(name=name, size=sizes.get(name),
                     relative_pct=_percent(strength),
                     members=[r["entity_id"] for r in rows])
        groups.append(group)
    groups.sort(key=lambda g: (-Decimal(g["mean_pct"]), g["name"]))
    return dict(summary, sectors=groups)
