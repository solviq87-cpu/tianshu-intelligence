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


def basis_changed(current, previous=None):
    """A declared action or a jump on the same cumulative adjustment scale."""
    return bool(current and (current["action"] != "none"
                or previous and current["series"] == previous["series"]
                and Decimal(current["factor"]) != Decimal(previous["factor"])))


def check_exact_amount(prices, shares, amount):
    """Each distinct open, high, low and close needs at least one traded share."""
    ticks = {Fraction(Decimal(p)) for p in prices}
    remaining = shares - len(ticks)
    minimum = sum(ticks) + remaining * min(ticks)
    maximum = sum(ticks) + remaining * max(ticks)
    if remaining < 0 or not minimum <= amount <= maximum:
        raise ValueError("成交金额与精确股数和当日四价矛盾")


def daily_bar(payload, price, amount, native):
    """Verify the unadjusted bar against the already validated close."""
    if (payload["price_basis"], payload["currency"], payload["volume_unit"]) != ("unadjusted", "CNY", "share"):
        raise ValueError("日线须为不复权人民币元与股")
    o, h, low, c = (_positive(payload[k]) for k in ("open", "high", "low", "close"))
    volume = payload["volume"]
    if (price != c or not low <= min(o, c) <= max(o, c) <= h
            or type(volume) is not int or not 0 < volume < 2**53):
        raise ValueError("日线高低、成交股数或收盘与核价不符")
    if amount is not None:
        # A daily bar declares exact shares, unlike a rounded exchange lot
        # display. Distinct OHLC prints consume volume even without a split
        # between auction and after-hours turnover.
        check_exact_amount((o, h, low, c), volume, amount)
    bar = {key: str(payload[key]) for key in ("open", "high", "low", "close", "volume")}
    if "no_price_limit" in payload:
        if payload["no_price_limit"] is not True or any(
                k in payload or native.get(k) is not None for k in ("upper_limit", "lower_limit", "limit_pct")):
            raise ValueError("无限价须有明确声明且不得与限价并存")
        bar["no_price_limit"] = True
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


def opening_result(opening, prior):
    """A matched opening price relative to that session's applicable reference."""
    change = _change(opening, prior)
    return dict(low_open=change < 0, gap_pct=_percent(change))


def limit_result(bar):
    """Price facts only. A touch says nothing about a tradeable queue or its time."""
    if not all(bar.get(k) for k in ("close", "high", "upper_limit")):
        return None
    upper = Decimal(bar["upper_limit"])
    if Decimal(bar["close"]) == upper:
        return "收盘涨停"
    return "触板未封" if Decimal(bar["high"]) == upper else "未触板"


# Financial-API docs/api/index/a-share-index.md (revision in ths_market).
# Keep the original spelling in the archive and explicitly assigned roles.
SHANGHAI_COMPOSITE = ("000001.SH", "上证指数", "上证综指")
_INDEX_KEYS = {normalized_id(name): group[0]
               for group in (SHANGHAI_COMPOSITE, ("399001.SZ", "深证成指"),
                             ("000300.SH", "399300.SZ", "沪深300")) for name in group}


def index_identity(name):
    """Strictly for rejecting conflicts. Positive evidence requires an exact name."""
    key = normalized_id(name)
    return _INDEX_KEYS.get(key, key)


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
        key = index_identity(item["name"])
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
    limits = [result for b in bars if (result := limit_result(b))]
    lower = [b for b in bars if b.get("lower_limit")]
    sealed, opened = limits.count("收盘涨停"), limits.count("触板未封")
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


def trade_detail(raw, price, stock):
    """Keep disclosed lot and money precision for cross-checks, never for scoring."""
    base = {"name", "volume", "volume_unit", "amount", "amount_unit"}
    optional = {"open_cny", "high_cny", "low_cny", "turnover_pct"}
    if (not isinstance(raw, dict) or not base <= raw.keys() <= base | optional
            or (raw["name"] is not None and (not isinstance(raw["name"], str) or not raw["name"].isprintable()))
            or raw["volume_unit"] not in ("share", "lot") or raw["amount_unit"] not in ("CNY", "wan_cny")
            or type(raw["volume"]) is not int or not 0 < raw["volume"] < 2**53):
        raise ValueError("实报名称、股数或金额单位与名册或行情合同不符")
    _positive(raw["amount"])
    for key in optional & raw.keys():
        _positive(raw[key], zero=key == "turnover_pct")
    opening = raw.get("open_cny", price)
    low, high = raw.get("low_cny"), raw.get("high_cny")
    if ((low is not None and low > min(opening, price))
            or (high is not None and high < max(opening, price))):
        return raw, "实报价格不在当天高低价之间"
    if not price_range(raw, stock):
        return raw, "实报高低价或开盘价超出当日涨跌停范围"
    volume, odd, amount, rounding = _units(raw)
    floor = low if low is not None else stock.get("limit_down_cny")
    ceiling = high if high is not None else stock.get("limit_up_cny")
    if (amount+rounding < price or (volume == 1 and not odd and abs(amount-Fraction(price)) > rounding)
            or (floor is not None and Fraction(floor)*(volume-odd) > amount+rounding)
            or (ceiling is not None and Fraction(ceiling)*(volume+odd) < amount-rounding)):
        return raw, "累计量额与可成交区间冲突"
    if not odd and not rounding and low is not None and high is not None:
        # A missing open adds no distinct price. Lots and rounded amounts keep their original tolerance.
        try:
            check_exact_amount((opening, high, low, price), volume, amount)
        except ValueError as exc:
            return raw, str(exc)
    return raw, None


def price_range(item, stock):
    upper, lower = stock.get("limit_up_cny"), stock.get("limit_down_cny")
    return all((lower is None or lower <= item[key]) and (upper is None or item[key] <= upper)
               for key in ("open_cny", "high_cny", "low_cny") if item.get(key) is not None)


def _units(row):
    if "volume_unit" not in row:
        return row["volume_shares"], 0, Fraction(row["amount_cny"]), 0
    lot = 100 if row["volume_unit"] == "lot" else 1
    scale = 10000 if row["amount_unit"] == "wan_cny" else 1
    return row["volume"] * lot, lot-1, Fraction(row["amount"]) * scale, scale if scale > 1 else 0


def comparable(a, b, *, later=False):
    """Same tick must agree. Cumulative volume, cash and range cannot shrink."""
    if a is None or b is None:
        return True
    if ("volume_unit" in a and a["volume_unit"] == b.get("volume_unit")
            and a["amount_unit"] == b.get("amount_unit")):
        # No conversion or display tolerance for values reported in like units.
        if any(a[k] > b[k] if later else a[k] != b[k] for k in ("volume", "amount")):
            return False
    else:
        x, v, cash, allowance = _units(a)
        y, w, total, margin = _units(b)
        if v == w:
            v = w = 0
        if allowance == margin:
            allowance = margin = 0
        if (x-y if later else abs(x-y)) > v+w or (cash-total if later else abs(cash-total)) > allowance+margin:
            return False
    for k in ("open_cny", "high_cny", "low_cny", "turnover_pct"):
        left, right = a.get(k), b.get(k)
        if left is None or right is None or left == right:
            continue
        if k == "turnover_pct":
            if abs(Fraction(right)-Fraction(left)) <= Fraction(1, 200):
                continue
        if not later or k == "open_cny" or (right > left) == (k == "low_cny"):
            return False
    return True
