"""Financial-API observation adapters, independent of credentials and transport.

Hithink-Tech-Org/Financial-API cb8ea21d, docs/api/news/{news-notice,
news-flash,stock-timeline-list}.md and docs/api/a-share/{financials,
financials-indicators,valuations-snapshot}.md. No article bodies, HTML,
official-risk certification or inferred disclosure times.
"""

from datetime import datetime, time
from decimal import Decimal
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, STOCK, _quote_number, _source_id
from .events import _document, _validate
from .facts import _check, _fingerprint, _text
from .research_rules import RESEARCH_FIELDS
from .ths import _date, _stamp


_STATEMENTS = {
    "income-statements": ("net_profit", "operating_income"),
    "balance-sheets": ("assets_total", "total_debt"),
    "cash-flow-statements": ("act_cash_flow_net", "pay_fixed_assets_etc_cash"),
}
ENDPOINTS = {
    "notice-list": "/api/news/notice/list",
    "notice-detail": "/api/news/notice/detail",
    "flash-list": "/api/news/flash/list",
    "stock-timeline-list": "/api/news/stock/timeline-list",
    **{k: "/api/a-share/financials/" + k for k in _STATEMENTS},
    "financial-indicators": "/api/a-share/financials/indicators",
    "valuations-snapshot": "/api/a-share/valuations/snapshot",
}
_INDICATORS = {
    "net_profit_yoy_growth_ratio": ("growth", "earnings_growth_pct"),
    "operating_income_yoy_growth_ratio": ("growth", "revenue_growth_pct"),
    "index_weighted_avg_roe": ("profitability", "roe_pct"),
    "assets_debt_ratio": ("solvency", "debt_assets_pct"),
}


def _entity(code):
    _check(isinstance(code, str) and re.fullmatch(r"[0-9]{6}\.(?:SZ|SH|BJ)", code), "须为单只完整A股代码")
    return code[-2:] + ":stock:" + code[:6]


def _string(value):
    _check(isinstance(value, str) and value and value.strip() == value and value.isprintable(),
           "原始字符串字段或游标缺失")
    return value


def _sequence(value):
    _check(value not in (".", "..") and re.fullmatch(r"[a-zA-Z0-9._~+=-]+", _string(value)), "公告序号不符")
    return value


def _digits(value):
    _check(re.fullmatch("[0-9]+", _string(value)), "快讯编号必须是十进制字符串")
    return value


def request(kind, params):
    """Validate one approved page or explicit financial window, without traversal."""
    _check(kind in ENDPOINTS and isinstance(params, dict), "非已接入公告或财务接口")
    p = dict(params)
    if kind == "notice-detail":
        _check(p.keys() == {"seq"}, "仅接受公告序号")
        _sequence(p["seq"])
    elif kind == "flash-list":
        _check(p.keys() == {"tag_id", "seq"} and type(p["tag_id"]) is int
               and p["tag_id"] in (21103, 34843, 21111), "须为A股、公告或异动快讯")
        _check(int(_digits(p["seq"])) < 2**63, "快讯游标溢出")
    elif kind == "valuations-snapshot":
        _check(p.keys() == {"thscodes"}, "估值仅支持当前快照")
        codes = _string(p["thscodes"]).split(",")
        _check(1 <= len(codes) <= 100 and len({_entity(c) for c in codes}) == len(codes), "估值代码重复或超限")
    else:
        _entity(p.get("thscode"))
        if kind in _STATEMENTS:
            _check(p.keys() <= {"thscode", "period", "limit", "start", "end"}
                   and p.get("period") in ("annual", "quarterly"), "缺报表类型或出现额外字段")
            if {"start", "end"} & p.keys():
                _check("limit" not in p and all(type(p.get(k)) is int for k in ("start", "end"))
                       and 0 <= p["start"] <= p["end"], "财报起止毫秒须同时给出且与期数互斥")
                start, end = (_stamp(p[k], datetime.max.replace(tzinfo=CHINA)) for k in ("start", "end"))
                _check((end.year - start.year, end.month, end.day, end.time()) <=
                       (10, start.month, start.day, start.time()), "报表区间超过十年")
            else:
                _check(type(p.setdefault("limit", 4)) is int and 1 <= p["limit"] <= 20, "财报限1至20期")
        elif kind == "financial-indicators":
            _check(p.keys() == {"thscode", "report"} and re.fullmatch("[0-9]{4}-[1-4]", _string(p["report"])),
                   "报告期须为年份和季度")
        elif kind == "stock-timeline-list":
            _check(p.keys() <= {"thscode", "offset", "size"} and _string(p.get("offset"))
                   and type(p.get("size", 1)) is int and 1 <= p.get("size", 1) <= 100, "分时新闻分页不符")
        else:
            _check(p.keys() <= {"thscode", "ctime", "limit", "classify"}
                   and _string(p.setdefault("ctime", "0")) and _string(p.setdefault("classify", "all"))
                   and type(p.setdefault("limit", 20)) is int and 1 <= p["limit"] <= 100, "公告分页不符")
    return p


def _timestamp(value, received):
    stamp = _stamp(value, received)
    _check(stamp and stamp.year >= 1990, "日期须为A股市场成立后的毫秒时间")
    return stamp


def _url(value):
    _document(_string(value))
    return value


def _page(data, key):
    items = data.get(key)
    _check(isinstance(items, list) and all(isinstance(i, dict) for i in items), "缺响应条目")
    return items


def _notice(data, kind, p, received):
    if kind == "notice-detail":
        _check(data["seq"] == p["seq"], "解读与公告序号不符")
        summary = data.get("summary")
        interpreted = []
        if summary is not None:
            _check(isinstance(summary, dict), "公告解读结构无效")
            interpreted = [_string(r["title"]) for r in _page(summary, "items")]
        # Only labels are retained. A report period is not its release date.
        return [dict(seq=data["seq"], guid=data.get("guid"), title=_string(data["title"]),
                     report_period=data.get("report_period"), topics=interpreted, published_at=None)], None
    items = []
    for item in _page(data, "items"):
        day = item.get("date")
        if day is not None:
            _check(_date(day) <= received.date(), "公告日期晚于实收日")
        items.append(dict(seq=_sequence(item["seq"]), guid=item.get("guid"), title=_string(item["title"]),
                          url=_url(item["pc_url"]), published_date=day, published_at=None,
                          cursor=_string(item["time"]), category=item.get("type"), note_type=item.get("note_type")))
    cursor = data.get("next_ctime")
    _check(len(items) <= p["limit"] and cursor == (items[-1]["cursor"] if items else None)
           and cursor != p["ctime"], "公告游标未前进或与末条不符")
    return items, cursor


def _news(data, kind, p, received):
    rows = []
    for item in _page(data, "items"):
        title = _string(item["title"])
        if kind == "flash-list":
            created, updated = (_timestamp(item[k], received) for k in ("create_time_ms", "update_time_ms"))
            _check(created <= updated, "快讯更新早于创建")
            rows.append(dict(id=_digits(item["id"]), cursor=_digits(item["seq"]), title=title,
                             created_at=created.isoformat(), updated_at=updated.isoformat(), published_at=None,
                             url=_url(item["encoded_url"])))
        else:
            at = item.get("publish_time_ms")
            rows.append(dict(id=_string(item["id"]), title=title, url=_url(item["jump_url"]),
                             source=item.get("source") or None,
                             published_at=_timestamp(at, received).isoformat() if at is not None else None))
    if kind == "flash-list":
        cursor = rows[-1]["cursor"] if rows else None
        _check(cursor != p["seq"] and (cursor is None or int(cursor) < 2**63), "快讯游标异常")
    else:
        _check(type(data.get("has_more")) is bool and len(rows) <= p.get("size", 100), "新闻分页不符")
        cursor = _string(data.get("offset")) if data["has_more"] else None
        _check(cursor is None or rows and cursor != p["offset"], "新闻游标未前进")
    return rows, cursor


def _statements(data, kind, p, received):
    rows = []
    for item in _page(data, "item"):
        end = _timestamp(item["period_end_ms"], received)
        quarter = {(3, 31): 1, (6, 30): 2, (9, 30): 3, (12, 31): 4}.get((end.month, end.day))
        fiscal = item["fiscal_period"]
        _check(item["thscode"] == p["thscode"] and item["ticker"] == p["thscode"][:6]
               and item["currency"] == "CNY" and item["period"] == p["period"] and end.time() == time.min
               and type(item["fiscal_year"]) is int and item["fiscal_year"] == end.year and quarter
               and (fiscal == f"Q{quarter}" or quarter == 4 and fiscal == "FY")
               and (quarter == 4 or p["period"] == "quarterly")
               and (not rows or rows[-1]["period_end_ms"] > item["period_end_ms"])
               and ("start" not in p or p["start"] <= item["period_end_ms"] <= p["end"]), "财报证券、币种或报告期冲突")
        released = item.get("report_date_ms")
        day = None if released is None else _timestamp(released, received).date()
        _check(day is None or day >= end.date(), "财报披露日早于报告期末")
        values = {k: _quote_number(item[k]) if item.get(k) is not None else None for k in _STATEMENTS[kind]}
        rows.append(dict(report=f"{end.year}-{quarter}", period_end_ms=item["period_end_ms"],
                         disclosed_on=day.isoformat() if day else None, amounts_cny=values))
    _check(data.get("timestamp") == (rows[0]["period_end_ms"] if rows else None)
           and len(rows) <= p.get("limit", 41), "报告期总时戳或期数冲突")
    return rows


def _indicators(data, p):
    _check(data["thscode"] == p["thscode"] and data["report"] == p["report"], "财务指标证券或报告期冲突")
    values = {}
    blocks = _page(data, "abilities")
    _check([b["ability"] for b in blocks] == ["growth", "profitability", "solvency", "operation", "cash-flow"],
           "财务指标能力块缺失或顺序冲突")
    for block in blocks:
        for indicator in _page(block, "indicators"):
            if (ref := _INDICATORS.get(indicator["index_id"])) is None:
                continue
            group, field = ref
            value = indicator["value"]
            _check(group == block["ability"] and field not in values, "指标类型冲突或重复")
            if value is not None:
                _check(re.fullmatch(r"[+-]?[0-9]+(?:\.[0-9]+)?", _string(value)), "财务百分数格式不符")
                value = _quote_number(Decimal(value))
            values[field] = value
    return [dict(report=p["report"], disclosed_on=None, percentages=values)]


def _valuation(data, p, received):
    codes = p["thscodes"].split(",")
    items = _page(data, "item")
    _check(type(data["total"]) is int and data["total"] == len(items)
           and [i["thscode"] for i in items] == codes, "估值股数、顺序或证券冲突")
    at = data.get("timestamp")
    metadata = None if at is None else _timestamp(at, received).isoformat()
    rows = []
    for item in items:
        _check(item["ticker"] == item["thscode"][:6], "估值代码冲突")
        value = item.get("pe_ttm")
        rows.append(dict(entity_id=_entity(item["thscode"]), metadata_max_at=metadata,
                         pe_ttm=_quote_number(value) if value is not None else None, observed_at=None))
    return rows


def parse(kind, params, data, received):
    """Only local receipt time is trusted as this adapter's first observation."""
    p = request(kind, params)
    _check(isinstance(data, dict) and isinstance(received, datetime) and received.utcoffset() is not None,
           "响应体或实收时点缺失")
    received = received.astimezone(CHINA)
    cursor = None
    try:
        if kind in _STATEMENTS:
            items = _statements(data, kind, p, received)
        elif kind == "financial-indicators":
            items = _indicators(data, p)
        elif kind == "valuations-snapshot":
            items = _valuation(data, p, received)
        elif kind.startswith("notice-"):
            items, cursor = _notice(data, kind, p, received)
        else:
            items, cursor = _news(data, kind, p, received)
        seen = set()
        for row in items:
            if "thscode" in p:
                row["entity_id"] = _entity(p["thscode"])
            row.update(origin=kind, received_time=received.isoformat())
            key = (row.get("entity_id"), row.get("id"), row.get("seq"), row.get("report"))
            _check(key not in seen, "重复证券、报告期或消息")
            seen.add(key)
    except (KeyError, TypeError, AttributeError) as exc:
        raise ValueError("公告或财务响应缺少必需字段") from exc
    return dict(kind=kind, received_time=received.isoformat(), items=items, next_cursor=cursor)


def link_notice(item, detail):
    """The list is the only documented association to the requested security."""
    _check(item["origin"] == "notice-list" and detail["origin"] == "notice-detail"
           and item["seq"] == detail["seq"] and item["title"] == detail["title"]
           and (not item["guid"] or not detail["guid"] or item["guid"] == detail["guid"])
           and parse_timestamp(item["received_time"]) <= parse_timestamp(detail["received_time"]),
           "解读与公告清单不匹配")
    return item | dict(analysis=detail)


def event_from_evidence(item, review, permit, now):
    """Bind a reviewed non-official report to the existing event contract.

    An opaque cursor, a report date and a flash creation clock are never a
    publication timestamp. Neither timing nor correction chains are inferred.
    """
    fields = {"event_id", "previous_id", "action", "entity_id", "sector", "source", "published_at",
              "category", "importance", "impact", "basis", "evidence_ref"}
    _check(isinstance(review, dict) and review.keys() == fields and item["origin"] in (
        "notice-list", "flash-list", "stock-timeline-list"), "缺独立原文、关联和风险分级核验")
    _check(isinstance(review["entity_id"], str) and STOCK.fullmatch(review["entity_id"])
           and item.get("entity_id", review["entity_id"]) == review["entity_id"]
           and item.get("source") in (None, review["source"]) and _text(review["evidence_ref"]),
           "消息证券、发布方或核验凭据冲突")
    published = parse_timestamp(review["published_at"])
    _check((not item.get("published_at") or published == parse_timestamp(item["published_at"]))
           and (not item.get("published_date") or published.astimezone(CHINA).date().isoformat() == item["published_date"]),
           "消息原始发布时间冲突")
    event = dict(review, url=item["url"], title=item["title"], kind="report", received_time=item["received_time"],
                 known_at=item["received_time"], evidence_ref=_fingerprint([item, review["evidence_ref"]]))
    _validate(event, permit, now)
    return event


def reconcile(kind, result, snapshot, *, excluded=()):
    """Match the stock scope. No date-only statement, metadata maximum or
    article interpretation certifies a dated research value or risk review.
    """
    _check(kind == result["kind"], "数据类型冲突")
    entities = {e["entity_id"] for e in snapshot["evidence"]}
    if kind == "notice-list":
        entities.update(excluded)
    for item in result["items"]:
        _check("entity_id" not in item or item["entity_id"] in entities, "公告或财务证券不在同批日线")


def verify_disclosure(indicator, statement, packet):
    """Check an independently dated research observation against a matching
    report and indicator. The provider's indicator alone has no release date.
    """
    p = packet["payload"]
    field = p["field"]
    _check(indicator["origin"] == "financial-indicators" and statement["origin"] in _STATEMENTS
           and indicator["entity_id"] == statement["entity_id"] == p["entity_id"] == packet["entity_id"]
           and indicator["report"] == statement["report"] and statement["disclosed_on"]
           and parse_timestamp(p["observed_at"]).astimezone(CHINA).date().isoformat() == statement["disclosed_on"]
           and parse_timestamp(p["known_at"]) >= max(parse_timestamp(i["received_time"]) for i in (statement, indicator)),
           "财务证据证券、报告期、披露或获知时间冲突")
    _check(indicator["percentages"].get(field) is not None and p["unit"] == RESEARCH_FIELDS[field]
           and _quote_number(p["value"]) == indicator["percentages"][field], "财务指标或单位冲突")
    return packet


def _check_notices(listings, snapshot, upstream, excluded):
    """A same-feed list can contradict full coverage, never establish it."""
    stocks = {r["entity_id"]: r for r in snapshot["evidence"]}
    day = snapshot["market"]["trade_date"]
    seen, covered = {}, {}
    for item in listings:
        key = item["entity_id"]
        # Adjacent approved pages can overlap. An exact repeat adds no fact.
        prior = seen.setdefault((key, item["seq"]), {})
        for field in ("title", "guid", "published_date"):
            value = item.get(field)
            if value:
                _check(prior.setdefault(field, value) == value, "同股同序号的公告清单互相冲突")
        # Disclosures may still be published during a suspension. Keep
        # checking page/detail conflicts, but there is no priced row to clear.
        if key in excluded:
            _check(key not in stocks, "未交易公告证券与本批日线冲突")
            continue
        if item.get("published_date") != day:
            continue
        if key not in covered:
            review = stocks[key].get("announcements") or {}
            covered[key] = None
            if (review.get("covered") is True and review.get("source")
                    and _source_id(review["source"]) == _source_id(upstream) and "items" in review):
                covered[key] = {r["title"] for r in review["items"] if r["entity_id"] == key
                                and parse_timestamp(r["published_at"]).astimezone(CHINA).date().isoformat() == day}
        _check(covered[key] is None or item["title"] in covered[key],
               "同源公告覆盖声明缺少清单内当日同股公告，须核对原件")


def reconcile_batch(results, snapshot, upstream, *, excluded=()):
    """Compare overlapping receipts only. Never fill in a risk label or release time."""
    listings, details, statements, indicators = [], {}, {}, {}
    for result in results:
        kind = result["kind"]
        for item in result["items"]:
            if kind == "notice-list":
                listings.append(item)
            elif kind == "notice-detail":
                details[item["seq"]] = item
            elif kind == "financial-indicators":
                indicators[item["entity_id"], item["report"]] = item
            elif kind in _STATEMENTS and item["disclosed_on"]:
                key = item["entity_id"], item["disclosed_on"]
                statements.setdefault(key, {}).setdefault(item["report"], item)
    for item in listings:
        if item["seq"] in details:
            link_notice(item, details[item["seq"]])
    if listings:
        _check_notices(listings, snapshot, upstream, excluded)
    if not statements or not indicators:
        return
    fields = {field for _, field in _INDICATORS.values()}
    for stock in snapshot["evidence"]:
        entity = stock["entity_id"]
        for packet in stock.get("research", ()):
            p = packet["payload"]
            if p["field"] not in fields or _source_id(p["upstream"]) != _source_id(upstream):
                continue
            released = parse_timestamp(p["observed_at"]).astimezone(CHINA).date().isoformat()
            reports = statements.get((entity, released), {})
            for period, report in reports.items():
                indicator = indicators.get((entity, period))
                if indicator and p["field"] in indicator["percentages"]:
                    # Two quarters may be disclosed together. Neither a matching
                    # percentage nor the most recent period resolves that tie.
                    _check(len(reports) == 1, "同日披露多个报告期，无法唯一核对财务分项")
                    verify_disclosure(indicator, report, packet)
