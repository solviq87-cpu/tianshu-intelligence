"""Optional point-in-time pairs for the private morning view. No quote or signal path."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import CHINA, _price, _source_id
from .facts import _check, _previous, _text
from .market import _change, _percent

# Only these ordinary sessions are supported. The rules can veto but never
# establish a trading day. The local permit supplies the dated market calendar.
_SERIES = {
    "US:index:SPX": ("标普500", "America/New_York", "close", "point"),
    "HK:index:HSI": ("恒生指数", "Asia/Hong_Kong", "close", "point"),
    "SGX:future:A50": ("富时中国A50期货", "Asia/Singapore", "trade", "point"),
    "FX:spot:USDCNH": ("美元兑离岸人民币", "UTC", "spot", "CNH/USD"),
    "COMEX:future:GC": ("黄金期货", "America/Chicago", "trade", "USD/troy_oz"),
}
_FIELDS = {"entity_id", "trade_date", "batch_id", "market", "market_date", "timezone", "phase",
           "unit", "contract", "role", "value", "upstream", "known_at", "evidence_ref"}


def morning_cutoff(day):
    return datetime.combine(date.fromisoformat(day), time(9, 10), CHINA)


def check_grant(grant, owner, source_check, *, route=None):
    _check(isinstance(grant, dict) and grant.keys() == {
        "trade_date", "batch_id", "source", "upstream", "valid_from", "valid_until", "evidence_ref",
        "calendar_source", "calendar_ref", "calendar_known_at", "instruments"}
        and grant["batch_id"] == owner["batch_id"] and _text(grant["evidence_ref"])
        and _text(grant["calendar_ref"]), "外围观察须单独核对同批用途和日历依据")
    for k in ("source", "upstream", "calendar_source"):
        source_check(grant[k], set(owner["sources"]), "intraday")
    _check(_source_id(grant["calendar_source"]) not in {_source_id(grant[k]) for k in ("source", "upstream")},
           "外围交易日历须独立于报价")
    cutoff = morning_cutoff(grant["trade_date"])
    start, end = (parse_timestamp(grant[k]) for k in ("valid_from", "valid_until"))
    _check(start <= cutoff < end <= parse_timestamp(owner["valid_until"])
           and parse_timestamp(grant["calendar_known_at"]) <= cutoff, "外围许可或日历未覆盖盘前时点")
    if route is not None:
        _check(all(grant[k] == route[k] for k in ("source", "upstream"))
               and parse_timestamp(owner["valid_from"]) <= start, "外围依据超出原名册交付范围")
    instruments = grant["instruments"]
    _check(isinstance(instruments, dict) and instruments and instruments.keys() <= _SERIES.keys(),
           "未核准外围品种")
    for key, spec in instruments.items():
        future = ":future:" in key
        _check(isinstance(spec, dict) and spec.keys() == ({"market_date", "is_open", "ordinary_session",
               "reference_time", "reference_open", "contract"} | ({"last_trade_date"} if future else set()))
               and spec["is_open"] is True and spec["ordinary_session"] is True and spec["reference_open"] is True,
               "缺少外围普通交易日与基准开市证明")
        if future:
            expiry = date.fromisoformat(spec["last_trade_date"])
            _check(spec["contract"] == expiry.isoformat()[:7] and date.fromisoformat(spec["market_date"]) <= expiry,
                   "外围期货须有未到期的明确月份合约")
        else:
            _check(spec["contract"] is None, "现货和指数不得拼接期货合约")
        reference_at = parse_timestamp(spec["reference_time"])
        _check(reference_at < cutoff, "外围基准须早于盘前截止")
        _market_time(key, reference_at, cutoff, reference=True)


def _closed(day):
    return day.weekday() >= 5 or (day.month, day.day) in ((1, 1), (12, 25))


def _market_time(key, stamp, cutoff, *, reference):
    _, zone, phase, _ = _SERIES[key]
    try:
        local = stamp.astimezone(ZoneInfo(zone))
    except ZoneInfoNotFoundError as exc:
        raise ValueError("缺少交易时区依据") from exc
    _check(local.utcoffset() == stamp.utcoffset(), "外围源时须保留市场实际时区偏移")
    day, at = local.date(), local.time()
    if phase == "close":
        # No indicative auction, half-day, after-hours quote or holiday carry.
        last = cutoff.date() - timedelta(days=1)
        while _closed(last):
            last -= timedelta(days=1)
        regular = at == time(16) if key == "US:index:SPX" else time(16, 8) <= at <= time(16, 10)
        _check(regular and (day < last if reference else day == last), "只支持前一常规交易日正式收盘及更早收盘基准")
    else:
        # Restrict futures and FX to two prints in one pre-authorized session.
        # A Chicago evening print belongs to the next exchange trade date.
        if key == "COMEX:future:GC":
            _check(at >= time(17), "黄金期货仅核对芝加哥晚段")
            day += timedelta(days=1)
        elif key == "SGX:future:A50":
            _check(at >= time(9), "A50仅核对日盘成交")
        _check(day == cutoff.date(), "外围观测与当日交易时段不符")
    _check(not _closed(day), "外围休市日不可作有效观测")
    return day.isoformat()


def overseas_pairs(snapshot, permit, source_check):
    """Validate both original v0 packets. Never accept a precomputed change or forecast."""
    grant, packets = permit.get("overseas"), snapshot.get("overseas")
    _check(snapshot["mode"] == "intraday" and isinstance(packets, list)
           and 0 < len(packets) <= 2 * len(_SERIES), "仅接收当日盘前核准的外围原件对")
    check_grant(grant, permit, source_check)
    day = snapshot["trade_date"]
    cutoff, captured = morning_cutoff(day), parse_timestamp(snapshot["as_of"])
    _check(grant["trade_date"] == day and captured <= cutoff
           and parse_timestamp(grant["calendar_known_at"]) <= captured, "外围原件或日历晚于本批盘前时点")
    since = datetime.combine(date.fromisoformat(_previous(day)), time(15), CHINA)
    start = parse_timestamp(grant["valid_from"])
    pairs = {}
    for packet in packets:
        validate_observation(packet)
        key, p = packet["entity_id"], packet["payload"]
        spec = grant["instruments"].get(key)
        _check(spec and packet["quality"] == "available" and packet["source"] == grant["source"]
               and p.keys() == _FIELDS and p["upstream"] == grant["upstream"] and _text(p["evidence_ref"])
               and p["entity_id"] == key and p["trade_date"] == day and p["batch_id"] == snapshot["batch_id"],
               "外围原件身份、来源、批次或字段不符")
        _, zone, phase, unit = _SERIES[key]
        role = p["role"]
        pair = pairs.setdefault(key, {})
        _check(role in ("value", "reference") and role not in pair and p["market"] == key.split(":")[0]
               and (p["timezone"], p["phase"], p["unit"], p["contract"]) == (zone, phase, unit, spec["contract"]),
               "外围重复、阶段或合约计价口径冲突")
        at = parse_timestamp(packet["source_time"])
        received, known = parse_timestamp(packet["received_time"]), parse_timestamp(p["known_at"])
        _check(start <= received <= known <= captured and
               p["market_date"] == _market_time(key, at, cutoff, reference=role == "reference"),
               "外围源时、交易日、首知或到件时点不符")
        if role == "reference":
            _check(at == parse_timestamp(spec["reference_time"]), "外围基准未按原定时点取值")
        else:
            _check(since < at and p["market_date"] == spec["market_date"]
                   and at > parse_timestamp(spec["reference_time"]), "外围现值错日、过早或不晚于基准")
        pair[role] = dict(value=str(_price(p["value"])), market_date=p["market_date"],
                          source_time=packet["source_time"], received_time=packet["received_time"], known_at=p["known_at"])
    rows = []
    for key, pair in pairs.items():
        _check(len(pair) == 2, "缺少外围同口径现值或基准")
        name, zone, phase, unit = _SERIES[key]
        rows.append(dict(entity_id=key, name=name, timezone=zone, phase=phase, unit=unit,
                         contract=grant["instruments"][key]["contract"], source=grant["source"],
                         upstream=grant["upstream"], **pair,
                         change_pct=_percent(_change(pair["value"]["value"], pair["reference"]["value"]))))
    return dict(rows=rows, missing=[s[0] for k, s in _SERIES.items() if k not in pairs])
