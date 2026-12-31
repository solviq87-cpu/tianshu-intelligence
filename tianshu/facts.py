"""Pure shared observation, identity, exchange calendar and evidence checks."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import re
import unicodedata

from contracts.daily_eligibility import RISK_REASONS
from contracts.observation import parse_timestamp
from tools.verify_daily import (CHINA, OBSERVATION_ONLY_FEEDS, STOCK, _reject_constant, _source_id,
                                _unique_object, normalized_id)

_LOW_COVERAGE = "全市场合格覆盖不足 80%，无法核实市场宽度"
CLOSING_AMOUNTS = frozenset(("main_inflow_cny", "float_cap_cny", "total_cap_cny"))

_RISK_MARKERS = {
    "停牌", "不可交易", "风险警示证券", "触发硬风险", "存在已确认的公告风险",
    "证券简称含风险警示或退市标记", "风险警示状态未知", "交易资格未知",
    "成交额不足500万元", "个股风险分达到85", "个股风险分缺失或无效",
    "风险证据缺失或快照不符", normalized_id(_LOW_COVERAGE),
} | {reason for states in RISK_REASONS.values() for reason in states.values()}

# Published mainland A-share closures (month, first day, last day), inclusive.
# These can disprove an opening claim, never establish one. See README for notices.
_CLOSURES = {
    2026: ((1, 1, 3), (2, 15, 23), (4, 4, 6), (5, 1, 5),
           (6, 19, 21), (9, 25, 27), (10, 1, 7)),
    2027: ((1, 1, 3), (2, 5, 13), (4, 3, 5), (5, 1, 5),
           (6, 9, 9), (9, 15, 15), (10, 1, 7)),
}


def _check(condition, message):
    if not condition:
        raise ValueError(message)


def _decision_sources(sources):
    """Use the same provider identities for decisions, official events and study evidence."""
    _check(OBSERVATION_ONLY_FEEDS.isdisjoint(map(_source_id, sources)),
           "仅供观察的来源不能作为正式判定、官方公告或成交条件依据")


def _scheduled_closure(day):
    return day.weekday() >= 5 or any(
        m == day.month and first <= day.day <= last
        for m, first, last in _CLOSURES.get(day.year, ())
    )


def _text(value, *, allow_risk_marker=False):
    # A populated field can still be an explicit marker for missing evidence.
    try:
        key = normalized_id(value)
        if allow_risk_marker:
            return True
        # The workbench joins verdicts with a semicolon, folded to ASCII by NFKC.
        # Compare whole markers only. Never infer a hard block from prose.
        parts = [part for part in key.split(";") if part]
        return bool(parts) and all(normalized_id(part) not in _RISK_MARKERS for part in parts)
    except ValueError:
        return False


def _simulated_source(name):
    """Reject explicit data labels. A product name alone cannot establish provenance."""
    key = normalized_id(name)
    # Exported column labels often join words with underscores or spaces.
    compact = re.sub(r"[\W_]+", "", key)
    if "synthetic" in compact or "合成" in compact:
        return True
    if re.search(r"(模拟|仿真|演示|示例|测试)(数据|行情|报价|日线|样本|来源|市场|快照|名册|公告|因子|基准|源)", compact):
        return True
    label = unicodedata.normalize("NFKC", name).casefold().replace("_", " ")
    marker = r"(?<![a-z0-9])(?:simulated|simulation|mock|demo|fixture|test)(?:quotes?|feed|data|market)?(?![a-z0-9])"
    return bool(re.search(marker, label) or re.search(marker, key) or re.fullmatch(marker, compact)
                or re.search(r"(?<!\w)(?:模拟|仿真|演示|示例|测试)(?!\w)", label))


def _bound_payload(packet, owner, entity, fields, close, verified, known, replay):
    payload = packet["payload"]
    _check(payload.keys() == {"entity_id", "trade_date", "batch_id", "upstream",
                              "evidence_ref", "known_at", *fields}
           and packet["entity_id"] == payload["entity_id"] == entity
           and payload["trade_date"] == owner["trade_date"] and payload["batch_id"] == owner["batch_id"]
           and _text(payload["evidence_ref"]), "补充行情的身份、日期、批次或凭据不符")
    _check(all(not set("/?#@").intersection(normalized_id(name))
               for name in (packet["source"], payload["upstream"])),
           "补充行情须用不含请求地址的来源名和上游名")
    source = parse_timestamp(packet["source_time"])
    receipt = parse_timestamp(packet["received_time"])
    available = parse_timestamp(payload["known_at"])
    _check(close <= source <= available <= known and receipt <= verified
           and (replay or receipt <= available), "补充行情时点不符")
    return payload


def _canonical(value):
    """Deterministic JSON retaining decimal numbers as numbers, not strings."""
    # Keep the original byte representation (including decimal precision),
    # without constructing a JSONEncoder for every key and primitive.
    kind = type(value)
    if kind is str:
        return json.encoder.encode_basestring(value)
    if kind is int:
        return str(value)
    if value is None:
        return "null"
    if kind is bool:
        return "true" if value else "false"
    if isinstance(value, Decimal):
        _check(value.is_finite(), "数值必须有限")
        return str(value)
    if isinstance(value, list):
        return "[" + ",".join(map(_canonical, value)) + "]"
    if isinstance(value, dict):
        return "{" + ",".join((json.encoder.encode_basestring(k) if type(k) is str else _canonical(k))
                              + ":" + _canonical(value[k])
                              for k in sorted(value)) + "}"
    return json.dumps(value, ensure_ascii=False, allow_nan=False)


def _fingerprint(obj):
    return sha256(_canonical(obj).encode()).hexdigest()


def snapshotter(market):
    """Bind observations to this market and, only when used, earlier evidence."""
    suffix = ("," + _canonical(market)).encode()

    def snapshot(original, evidence, derived=None):
        digest = sha256(("[" + _canonical(original) + "," + _canonical(evidence)).encode())
        digest.update(suffix)
        if derived is not None:
            digest.update(("," + _canonical(derived)).encode())
        digest.update(b"]")
        return digest.hexdigest()

    return snapshot


def _previous(day):
    """A missing expected weekday must break the series. Never fill a price gap."""
    prev = date.fromisoformat(day) - timedelta(days=1)
    while _scheduled_closure(prev):
        prev -= timedelta(days=1)
    return prev.isoformat()


def _utc(value: datetime | str) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("留档时刻必须含时区")
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds")


def _risk(record):
    if not isinstance(record, dict):
        return "unknown", "缺少风险依据"
    _check(record.keys() <= {"covered", "blocked", "reason"}, "风险证据含未核验字段")
    reason = record.get("reason")
    if record.get("blocked") is True:
        return "block", reason if _text(reason, allow_risk_marker=True) else "触发硬风险"
    if record.get("covered") is True and record.get("blocked") is False and _text(reason):
        return "clear", reason
    return "unknown", "覆盖或审核依据不足"


def _announcements(record, entity, cutoff):
    if record is None:
        return "unknown", "公告覆盖未知"
    _check(isinstance(record, dict) and record.keys() <= {"covered", "source", "items"},
           "公告汇总格式有误或含未核验字段")
    if "items" not in record:
        return "unknown", "公告覆盖未知"
    _check(isinstance(record["items"], list), "公告明细必须为数组")
    complete = record.get("covered") is True and _text(record.get("source"))
    titles, blocked_titles = [], []
    for item in record["items"]:
        _check(isinstance(item, dict) and item.get("entity_id") == entity,
               "公告与证券身份不符")
        _check(item.keys() <= {"entity_id", "title", "published_at", "known_at", "blocked"},
               "公告记录含未核验字段")
        published = parse_timestamp(item.get("published_at"))
        known = parse_timestamp(item.get("known_at"))
        _check(published <= known <= cutoff, "公告发布时间或首次获知时间不符")
        hard = item.get("blocked") is True
        has_title = _text(item.get("title"), allow_risk_marker=hard)
        complete &= has_title and type(item.get("blocked")) is bool
        if hard:
            blocked_titles.append(item["title"] if has_title else "存在已确认的公告风险")
        if has_title:
            titles.append(item["title"])
    if blocked_titles:
        return "block", "；".join(blocked_titles)
    if not complete:
        return "unknown", "公告覆盖或研判不完整"
    return "clear", "；".join(titles) or "已核对覆盖范围，无相关公告"


def traded_scope(master):
    """Return only the independently identified trading subset. Never infer status from absent quotes."""
    stocks = master["securities"]
    _check(isinstance(stocks, dict) and stocks, "未提供本批证券名册")
    traded = {}
    fields = {"name", "sector", "trade_status", "is_st", "tradable"}
    for key, stock in stocks.items():
        state = stock.get("trade_status")
        expected = fields | {"volume_shares", "amount_cny", "evidence_ref"} if state == "no_trade" else fields
        _check(_text(stock.get("name")) and _text(stock.get("sector")), "缺少证券名称或板块")
        _check(STOCK.fullmatch(key) and stock.keys() == expected
               and type(stock["is_st"]) is bool and type(stock["tradable"]) is bool
               and state in ("traded", "suspended", "no_trade"), "本批证券身份或交易状态未核实")
        if state == "traded":
            traded[key] = stock
            continue
        _check(stock["tradable"] is False, "未交易证券不能标为可交易")
        if state == "no_trade":
            known = parse_timestamp(master["known_at"]).astimezone(CHINA)
            _check(known.date().isoformat() == master["trade_date"] and known.hour >= 15
                   and _text(stock["evidence_ref"]) and type(stock["volume_shares"]) is int
                   and stock["volume_shares"] == 0 and type(stock["amount_cny"]) in (int, Decimal)
                   and stock["amount_cny"] == 0, "无成交须有当日收盘后可核的零股、零元原件")
    _check(traded, "本批没有可核对的成交，不生成空收盘结果")
    return traded


def _count(x):
    if x is not None and (type(x) is not int or not 0 <= x < 2**53):
        raise ValueError("数量和连板数须为非负整数")
    return x


def complete_traded_scope(run):
    """Account for the whole denominator without fabricating prices for non-trades."""
    breadth = run.get("breadth") or {}
    rows, excluded = run["rows"], run.get("excluded", [])
    if (not rows or not isinstance(excluded, list)
            or _count(breadth.get("qualified_observed")) != len(rows)
            or _count(breadth.get("universe_size")) != len(rows) + len(excluded)):
        return False
    evidence = run.get("session_evidence")
    if not excluded and not evidence:
        return True
    # The public exclusion labels alone cannot distinguish a proven suspension
    # or zero-volume close from a missing quote or failed request.
    if (run.get("mode") not in ("daily", "historical") or not _text(run.get("authorization_ref"))
            or not isinstance(evidence, str)):
        return False
    calendar, master = json.loads(evidence, parse_float=Decimal, parse_constant=_reject_constant,
                                  object_pairs_hook=_unique_object)
    cutoff = parse_timestamp(run["as_of"])
    _check(calendar["is_open"] is True and parse_timestamp(calendar["session_close"]) ==
           parse_timestamp(run["trade_date"] + "T15:00:00+08:00") <= cutoff
           and all(v["trade_date"] == run["trade_date"] and parse_timestamp(v["known_at"]) <= cutoff
                   for v in (calendar, master)), "全市场排除依据跨日或晚于本批判定")
    traded = traded_scope(master)
    expected = [dict(entity_id=k, name=v["name"], reason="停牌" if v["trade_status"] == "suspended" else "全天无成交")
                for k, v in sorted(master["securities"].items()) if k not in traded]
    _check(excluded == expected and len(rows) == len(traded)
           and {row["entity_id"] for row in rows} == traded.keys(), "成交或排除名单与当日已核名册不符")
    # Here every unobserved security is accounted for. None can absorb an
    # unmatched rising, falling or unchanged trade in the market partition.
    up = down = 0
    for row in rows:
        stock = traded[row["entity_id"]]
        _check((row["name"], row["sector"]) == (stock["name"], stock["sector"])
               and (row["status"] == "blocked" or not stock["is_st"] and stock["tradable"]),
               "已成交证券的身份或原风险状态与名册不符")
        price, prior = Decimal(row["price"]), Decimal(row["prior"])
        up += price > prior
        down += price < prior
    return (up, down, len(rows)-up-down) == tuple(
        _count(breadth.get(k)) for k in ("qualified_up", "qualified_down", "qualified_flat"))
