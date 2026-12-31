"""Offline comparison of one A-share close batch with independent evidence."""

import argparse
import json
import re
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from urllib.parse import urlsplit

from contracts.observation import parse_timestamp, validate_observation

CHINA = timezone(timedelta(hours=8))
# Strict projection for the comparison only. Never discard a source conflict
# when projecting the richer business snapshot into this format.
QUOTE_FIELDS = {
    "batch_id", "entity_id", "trade_date", "trade_status",
    "close_cny_unadjusted", "reference_close_cny",
}
STOCK = re.compile(r"(?:SH|SZ|BJ):stock:[0-9]{6}")
SSE_COLUMNS = ("name,last,chg_rate,change,amount,volume,open,prev_close,ask,bid,high,low,"
               "tradephase,turnover_ratio,totalValue,amp_rate,circulating,up_limit,down_limit,"
               "fp_volume,fp_amount,cpxxprodusta,cpxxlmttype,fp_phase")
SZSE_COLUMNS = frozenset((
    "code name close open now high low volume amount delta deltaPercent lastVolume marketTime "
    "sellbuy5 sellbuy1 picupdata picdowndata picavgprice groupId volumeAhT amountAhT "
    "tradingPhaseCode1 tradingPhaseCode2 isCDR isNoProfit isVoteDifferent isVIE isRegistration "
    "change20PerLimit isDelisting"
).split())


def _unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON 字段重复")
        result[key] = value
    return result


def _reject_constant(_):
    raise ValueError("JSON 不能含有非有限数值")


def _load(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=_unique_object,
                         parse_float=Decimal, parse_constant=_reject_constant)


def _quote_number(value):
    if type(value) not in (int, Decimal) or not Decimal(value).is_finite():
        raise ValueError("报价数值无效")
    number = Decimal(value)
    if abs(number.as_tuple().exponent) > 256 or number.adjusted() > 256:
        raise ValueError("报价超出可精确核对范围")
    return value


def _price(value):
    if _quote_number(value) <= 0:
        raise ValueError("收盘价与参考前收必须是有限正数")
    return value


def _in_units(value, scale):
    """Convert a documented decimal unit to integer subunits without rounding."""
    if type(value) not in (int, Decimal):
        raise ValueError("量额或换手单位数值不正确")
    number = Decimal(value)
    if (not number.is_finite() or number < 0 or abs(number.as_tuple().exponent) > 256
            or number.adjusted() > 256):
        raise ValueError("量额或换手超出核对范围")
    units = Fraction(number) * scale
    if units.denominator != 1:
        raise ValueError("输入精度与披露口径不符")
    return units.numerator


def daily_measures(record, native=None):
    """Map supplied close evidence only. Never fetch or infer missing trades."""
    if native:
        if record.get("name") != native["name"] or record.get("amount_unit", "CNY") != "CNY":
            raise ValueError("收盘原表与证券名称或金额单位冲突")
        if "turnover_bp" in native:
            if "turnover_bp" in record and (type(record["turnover_bp"]) is bool
                                            or record["turnover_bp"] != native["turnover_bp"]):
                raise ValueError("申报基点换手与收盘原表冲突")
            record = record | {"turnover_bp": native["turnover_bp"]}
        fields = ("auction_cny", "after_hours_cny")
        if "amount_parts" in record:
            parts = record["amount_parts"]
            if not isinstance(parts, dict) or any(parts.get(k) != native[k] for k in fields):
                raise ValueError("申报成交额组成与收盘原表冲突")
        millis = sum(_in_units(native[k], 1000) for k in fields)
        exact = Decimal(f"{millis}e-3")
        declared = record.get("amount", exact)
        if type(declared) not in (int, Decimal) or declared != exact:
            raise ValueError("申报成交额与收盘原表冲突")
        record = record | {"amount": exact, "amount_unit": "CNY"}
    turnover = record.get("turnover_pct")
    if "turnover_bp" in record:
        points = record["turnover_bp"]
        measured = None if points is None else Decimal(f"{_in_units(points, 1)}e-2")
        if "turnover_pct" in record and (turnover != measured or
                (turnover is not None and type(turnover) not in (int, Decimal))):
            raise ValueError("换手率百分点与基点证据冲突")
        turnover = measured

    amount = record.get("amount")
    if "amount_parts" not in record:
        return amount, turnover
    parts = record["amount_parts"]
    keys = {"auction_cny", "after_hours_cny", "total_wan_cny"}
    if not isinstance(parts, dict) or parts.keys() - keys or record.get("amount_unit") != "CNY":
        raise ValueError("成交额分项或人民币单位未核实")
    units = {k: _in_units(v, 100 if k == "total_wan_cny" else 1000)
             for k, v in parts.items() if v is not None}
    if units.keys() != keys:
        if amount is not None:
            raise ValueError("总额与不完整的成交额分项不能混用")
        return None, turnover
    # Only for reports whose total is the two disjoint parts, shown to
    # 0.01 万元. Convert yuan to thousandths, compare in hundreds of yuan.
    millis = units["auction_cny"] + units["after_hours_cny"]
    if (millis + 50_000) // 100_000 != units["total_wan_cny"]:
        raise ValueError("竞价与盘后成交额合计不符，须核实统计范围")
    exact = Decimal(f"{millis}e-3")
    if "amount" in record and (type(amount) not in (int, Decimal) or amount != exact):
        raise ValueError("申报成交额与原始分项冲突")
    return exact, turnover


def normalized_id(value):
    if not isinstance(value, str) or not value or not value.isprintable() or value != value.strip():
        raise ValueError("来源、上游、批次或证据索引缺失")
    key = "".join(unicodedata.normalize("NFKC", value).casefold().split())
    if key in {"", "-", "--", "—", "?", "n/a", "none", "null", "unknown", "unverified",
               "未知", "不明", "缺失", "未核实", "未授权", "待核实", "无", "未核验",
               "待核验", "未覆盖", "不详", "资料不足", "未确认", "待确认", "暂无数据",
               "未审核", "待审核", "待补充", "nan", "暂无", "未分类", "未提供",
               "待定", "不适用", "缺少风险依据", "覆盖或审核依据不足",
               "公告覆盖未知", "公告覆盖或研判不完整"}:
        raise ValueError("来源、上游、批次或证据索引不明")
    return key


# These are conservative exclusions, never a grant or proof of independence.
# Keep the established Financial-API quota key across in-day upgrades.
_FEEDS = (
    ("sse", ("sse.com.cn",), ("上交所", "上海证券交易所", "shanghaistockexchange", "xshg", "sse-close")),
    # SZSE also publishes through sse.org.cn.
    ("szse", ("szse.cn", "sse.org.cn"), ("深交所", "深圳证券交易所", "shenzhenstockexchange", "xshe", "szse-close")),
    ("bse", ("bse.cn",), ("北交所", "北京证券交易所", "beijingstockexchange", "xbse")),
    ("eastmoney", ("eastmoney.com", "eastmoney.com.cn"),
     ("东财", "东方财富", "东方财富网", "akshare-em", "akshare-东财", "efinance-em", "efinance",
      "akshare-em-daily", "akshare-em-minute", "cnequity-em", "eastmoney-public-history",
      "stock-data-hub-efinance", "efinance-fund", "eastmoney-clist", "akshare-spot-em", "akshare-day-em")),
    ("tencent", ("gtimg.cn", "gtimg.com", "qq.com"),
     ("腾讯", "腾讯财经", "腾讯证券", "腾讯自选股", "akshare-tencent-daily", "easyquotation-tencent",
      "ashare-tencent-route", "tencent-quote")),
    ("sina", ("sina.com.cn", "sinajs.cn", "sina.cn"),
     ("新浪", "新浪财经", "akshare-sina-minute", "akshare-sina-daily", "easyquotation-sina", "sina-quote")),
    ("tdx", ("tdx.com.cn",), ("通达信", "mootdx", "pytdx", "pytdx-quote-route", "stock-data-hub-pytdx",
      "tdx-tq", "tdx_tq", "tqcenter", "tq", "tdx-tq-day", "通达信tq", "tdxquant", "tdx-tq-pricevol", "tdx-tq-snapshot")),
    ("xueqiu", ("xueqiu.com",), ("雪球", "akshare-xq")),
    ("baostock", ("baostock.com",), ("baostock-day",)),
    ("ashareapi", ("ashareapi.com",), ("ashare-api", "ashareapi-quote", "ashareapi-changedist")),
    ("tickflow", ("tickflow.org",), ("tickflow-api", "tickflow-quote", "tickflow-quotes", "tickflow.free()")),
    ("fuyao.aicubes.cn", ("fuyao.aicubes.cn", "10jqka.com.cn"),
     ("ths", "同花顺", "同花顺金融", "扶摇", "同花顺扶摇", "hithink", "hithink-financial-api")),
    ("cninfo", ("cninfo.com.cn",), ("巨潮", "巨潮资讯", "巨潮资讯网")),
)
_IDENTITIES = {v: key for key, domains, names in _FEEDS for v in (key, *domains, *names)}
# A provider's quote timestamp alone does not establish venue time or
# independent upstream provenance. This restriction is shared by all readers.
OBSERVATION_ONLY_FEEDS = frozenset(("ashareapi", "multi", "tickflow"))


def _source_id(value):
    key = normalized_id(value)
    parsed = urlsplit(key if "://" in key or key.startswith("//") else "//" + key)
    if parsed.username is not None or parsed.query or parsed.fragment:
        raise ValueError("来源标识不能包含账号、请求参数或链接片段")
    # The DNS spelling, not a scheme, report path or port, identifies a
    # provider host. Do not interpret ambiguous escapes as another source.
    if not parsed.hostname or "%" in parsed.netloc or "\\" in parsed.netloc:
        raise ValueError("来源主机缺失或含不明确的转义字符")
    host = normalized_id(parsed.hostname.replace("。", ".").removesuffix("."))
    if "." in host:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise ValueError("来源域名格式不符") from exc
        if host.endswith("."):
            raise ValueError("来源域名格式不符")
    # AKShare names the upstream in many exported functions. Its APIs
    # are not independent checks of their own provider. Preserve the
    # known pre-rename spellings without treating every AKShare feed alike.
    function = host.removesuffix("()")
    api = function.rsplit(".", 1)[-1] if function.startswith(("akshare.", "ak.")) else function
    # In the 1.20.45 rename table the two word orders refer to different
    # providers. Persisted budgets and raw evidence may still use either.
    if api in {"stock_zh_a_hist", "index_zh_a_hist", "stock_profit_forecast",
               "stock_individual_fund_flow", "stock_individual_fund_flow_rank",
               "stock_concept_fund_flow_hist", "stock_main_fund_flow", "stock_market_fund_flow",
               "stock_sector_fund_flow_hist", "stock_sector_fund_flow_rank", "stock_sector_fund_flow_summary"}:
        return "eastmoney"
    if api in {"stock_fund_flow_individual", "stock_fund_flow_concept",
               "stock_fund_flow_industry", "stock_fund_flow_big_deal"}:
        return "fuyao.aicubes.cn"
    if api in {"stock_zh_a_spot", "stock_zh_a_minute", "stock_zh_a_daily", "stock_zh_a_cdr_daily",
               "stock_zh_kcb_spot", "stock_zh_kcb_daily", "stock_zh_index_daily", "stock_zh_index_spot",
               "stock_restricted_shares"}:
        return "sina"
    if api in {"stock_zh_a_tick_tx_js", "stock_zh_ah_daily", "stock_zh_ah_name", "stock_zh_ah_spot"}:
        return "tencent"
    match = (re.fullmatch(r"(?:stock|index)_[a-z0-9_]+_(em|sina|tx|xq|ths|sse|szse|cninfo)", api)
             or re.fullmatch(r"stock_(em|sina|sse|szse)_[a-z0-9_]+", api))
    if match:
        tag = match.group(1)
        return {"em": "eastmoney", "tx": "tencent", "xq": "xueqiu", "ths": "fuyao.aicubes.cn"}.get(tag, tag)
    if re.fullmatch(r"(?:tqcenter(?:\.tq)?|tq)\.(?:get_[a-z0-9_]+|subscribe_hq|refresh_cache)", function):
        return "tdx"
    if host in _IDENTITIES:
        return _IDENTITIES[host]
    for key, domains, _ in _FEEDS:
        if any(host.endswith("." + d) for d in domains):
            return key
    return host


def feed_host(host):
    """Identify a known direct provider even when two routes use different names."""
    if ":" in host:  # A literal IPv6 address is not a provider name.
        return None
    key = _source_id(host)
    return key if key in _IDENTITIES.values() else None


def _attribution(source, origin, entities):
    """A mixed batch must name the actual provider and receipt of every security."""
    lead = source, origin["upstream"]
    for value in lead:
        normalized_id(value)
    labels = {lead}
    receipts = {normalized_id(origin["evidence_ref"])}
    if "origins" in origin:
        table = origin["origins"]
        if (not isinstance(table, dict) or not isinstance(entities, dict) or table.keys() != entities.keys()):
            raise ValueError("分组来路未逐股覆盖原证券范围")
        labels.clear()
        for key, item in table.items():
            if (not isinstance(key, str) or not isinstance(item, dict)
                    or item.keys() != {"source", "upstream", "evidence_ref"}):
                raise ValueError("逐股来源、上游或原件索引缺失")
            pair = item["source"], item["upstream"]
            if not all(isinstance(v, str) for v in pair):
                raise ValueError("逐股来源或上游格式错误")
            venue = {"sse": "SH:stock:60", "szse": "SZ:stock:00"}.get(_source_id(pair[1]))
            if venue and not key.startswith(venue):
                raise ValueError("原表与证券交易所不符")
            labels.add(pair)
            receipts.add(normalized_id(item["evidence_ref"]))
        if len(labels) != 2 or lead not in labels:
            raise ValueError("分组摘要和实际来源不符")
    partners = set()
    for pair in labels:
        names = set(map(_source_id, pair))
        if names & OBSERVATION_ONLY_FEEDS:
            raise ValueError("聚合观察缺可核上游与逐股时点，不得参与独立核价")
        if names & partners:
            raise ValueError("备用来源与主来源共用上游")
        partners.update(names)
    return partners, receipts


def _verify_origins(reference, day, end, cutoff):
    primary, other = reference["quote_origin"], reference["benchmark"]
    common = {"upstream", "evidence_ref"}
    if (not isinstance(primary, dict) or primary.keys() - {"origins"} != common
            or not isinstance(other, dict) or other.keys() - {"clocks", "origins", "exchange_rows"} != common | {
                "source", "batch_id", "trade_date", "source_time", "received_time", "known_at"}):
        raise ValueError("行情或独立核价来源字段缺失或多余")
    if "origins" in other and "clocks" not in other:
        raise ValueError("分组核价必须保留逐股源端和接收时刻")
    primary_ids, quote_refs = _attribution(reference["source"], primary, reference["closes"])
    other_ids, other_refs = _attribution(other["source"], other, reference["closes"])
    if primary_ids & other_ids:
        raise ValueError("行情与核价基准为同源或共用上游")
    if quote_refs & other_refs or normalized_id(reference["batch_id"]) == normalized_id(other["batch_id"]):
        raise ValueError("核价不能复用待验批次或同一份原始证据")
    try:
        source = parse_timestamp(other["source_time"])
        received = parse_timestamp(other["received_time"])
        known = parse_timestamp(other["known_at"])
    except ValueError as exc:
        raise ValueError("核价基准须提供真实源时刻、接收和可知时刻") from exc
    if (other["trade_date"] != day or source.astimezone(CHINA).date().isoformat() != day
            or known.astimezone(CHINA).date().isoformat() != day
            or not end <= source <= received <= cutoff or not source <= known <= cutoff):
        raise ValueError("独立核价交易日或时点不符")
    if "clocks" in other:
        clocks = other["clocks"]
        if (not isinstance(clocks, dict) or not clocks or not isinstance(reference["closes"], dict)
                or clocks.keys() != reference["closes"].keys()):
            raise ValueError("逐股核价时刻未覆盖同一证券范围")
        stamps, arrivals = [], []
        for clock in clocks.values():
            if not isinstance(clock, dict) or clock.keys() != {"source_time", "received_time"}:
                raise ValueError("逐股核价时刻字段不符")
            t, at = parse_timestamp(clock["source_time"]), parse_timestamp(clock["received_time"])
            # A historical file may arrive later. No constituent may have
            # originated after the instant this evidence was declared knowable.
            if (not end <= t <= at <= received or t > known
                    or t.astimezone(CHINA).date().isoformat() != day):
                raise ValueError("逐股核价交易日或时刻冲突")
            stamps.append(t)
            arrivals.append(at)
        if min(stamps) != source or max(arrivals) != received:
            raise ValueError("核价汇总时刻与原件不符")


def _reported_number(value):
    if isinstance(value, str) and re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value):
        value = Decimal(value)
    return _quote_number(value)


def _local_stamp(value, pattern):
    try:
        at = datetime.strptime(value, pattern).replace(tzinfo=CHINA)
    except (TypeError, ValueError) as exc:
        raise ValueError("原表缺少完整有效的源端日期和时刻") from exc
    if value != at.strftime(pattern):
        raise ValueError("原表源端时间格式不符")
    return at


def _exchange_close(record):
    """Project only the verified mainland stock close formats into the v0 envelope."""
    source, raw = record["source"], record["raw_close"]
    keys = {"entity_id", "source", "batch_id", "quality", "received_time", "raw_close"}
    if not isinstance(raw, dict) or record["quality"] != "available":
        raise ValueError("收盘原表缺失或不可用")
    if source == "SSE":
        if (record.keys() != keys | {"select"} or record["select"] != SSE_COLUMNS
                or raw.keys() != {"code", "date", "time", "snap"}
                or type(raw["date"]) is not int or type(raw["time"]) is not int
                or not isinstance(raw["snap"], list) or len(raw["snap"]) != 24):
            raise ValueError("沪市收盘原表列序或结构不符")
        q = dict(zip(SSE_COLUMNS.split(","), raw["snap"], strict=True))
        if q["tradephase"].strip() != "E110" or q["fp_phase"].strip() != "D0":
            raise ValueError("沪市收盘或盘后状态未核实")
        if len(str(raw["date"])) != 8 or len(str(raw["time"])) != 6:
            raise ValueError("沪市源端日期或时刻不完整")
        stamp = f'{raw["date"]}{raw["time"]}'
        at = _local_stamp(stamp, "%Y%m%d%H%M%S")
        entity = "SH:stock:" + raw["code"]
        last, prior, change = q["last"], q["prev_close"], q["change"]
        post_volume, post_amount = q["fp_volume"], q["fp_amount"]
        bp = q["turnover_ratio"]
        measures = {"turnover_bp": None if bp is None else _in_units(bp, 1)}
    elif source == "SZSE":
        if (record.keys() != keys or raw.keys() != {"code", "datetime", "data", "message"}
                or raw["code"] != "0" or raw["message"] != "成功" or not isinstance(raw["data"], dict)):
            raise ValueError("深市收盘原表缺失或源端返回失败")
        q = raw["data"]
        if (q.keys() - SZSE_COLUMNS or q["tradingPhaseCode1"] != "00" or q["tradingPhaseCode2"] != "00"
                or q["isCDR"] is not False or q["isDelisting"] is not None):
            raise ValueError("深市交易状态或普通股票类型未核实")
        at = _local_stamp(q["marketTime"], "%Y-%m-%d %H:%M:%S")
        if raw["datetime"] != at.strftime("%Y-%m-%d %H:%M"):
            raise ValueError("深市源端时刻不符")
        entity = "SZ:stock:" + q["code"]
        # In this feed 'close' is the applicable previous close.
        last, prior, change = q["now"], q["close"], q["delta"]
        post_volume, post_amount = q["volumeAhT"], q["amountAhT"]
        measures = {}
    else:
        raise ValueError("不支持该收盘原表来源")
    if (at.date().isoformat() < "2026-07-06" or (at.hour, at.minute) < (15, 30)
            or not re.fullmatch(r"(?:SH:stock:60|SZ:stock:00)[0-9]{4}", entity)):
        raise ValueError("原表不在已核对的沪深主板盘后时段或证券范围")
    last, prior, change = map(_reported_number, (last, prior, change))
    _price(prior)
    low, opening, high = (_price(_reported_number(q[k])) for k in ("low", "open", "high"))
    if (not low <= opening <= high or not low <= last <= high
            or Fraction(last) - Fraction(prior) != Fraction(change)):
        raise ValueError("收盘原表价格区间或涨跌额冲突")
    if source == "SSE":
        upper = _reported_number(q["up_limit"]) if q["up_limit"] is not None else None
        lower = _reported_number(q["down_limit"]) if q["down_limit"] is not None else None
        if (upper and upper < high) or (lower and not 0 < lower <= low):
            raise ValueError("沪市成交价格超出原表涨跌停范围")
    rate = q.get("chg_rate" if source == "SSE" else "deltaPercent")
    if rate is not None:
        # The displayed rate is in percentage points, to two decimal places.
        # Allow either rounding at an exact tie. Never score from this field.
        reported = Fraction(_reported_number(rate))
        exact = Fraction(change) * 100 / Fraction(prior)
        if (reported * exact < 0 or (reported * 100).denominator != 1
                or abs(reported - exact) > Fraction(1, 200)):
            raise ValueError("收盘原表涨跌幅与涨跌额、适用前收冲突")
    volume = _in_units(q["volume"], 1)
    amount = Fraction(_in_units(q["amount"], 1000), 1000)
    if volume <= 0 or amount <= 0:
        raise ValueError("缺少实际成交量额")
    # SZSE displays whole lots. Bound the range, never reconstruct an
    # exact share count or a turnover rate from this display.
    minimum, maximum = volume, volume
    if source == "SZSE":
        minimum, maximum = volume * 100 - 99, volume * 100 + 99
        if "picupdata" in q:
            series = q["picupdata"]
            if not isinstance(series, list) or not all(isinstance(p, list) and len(p) >= 2 for p in series):
                raise ValueError("深市收市记录格式不符")
            for clock in ("15:00", "15:30"):
                if [_reported_number(p[1]) for p in series if p[0] == clock] != [last]:
                    raise ValueError("深市收市记录与收盘价冲突")
    if not Fraction(low) * minimum <= amount <= Fraction(high) * maximum:
        raise ValueError("竞价成交量额与高低价不相容")
    shares = _in_units(post_volume, 1) * (100 if source == "SZSE" else 1)
    if Fraction(last) * shares * 1000 != _in_units(post_amount, 1000):
        raise ValueError("盘后固定价格成交量额不符")
    normalized_id(q["name"])
    measures.update(name=q["name"], auction_cny=q["amount"], after_hours_cny=post_amount,
                    auction_volume_upper_shares=maximum)
    # SZSE's whole-lot display does not establish an exact share count.
    bar = dict(open=str(opening), high=str(high), low=str(low), close=str(last),
               volume=str(volume + shares) if source == "SSE" else None)
    if source == "SSE":
        if upper:
            bar["upper_limit"] = str(upper)
        if lower:
            bar["lower_limit"] = str(lower)
    measures["bar"] = bar
    row = {k: record[k] for k in ("entity_id", "source", "quality", "received_time")}
    row.update(schema_version=0, source_time=at.isoformat(), payload=dict(
        entity_id=entity, batch_id=record["batch_id"], trade_date=at.date().isoformat(),
        trade_status="traded", close_cny_unadjusted=last, reference_close_cny=prior))
    return row, measures


def _independent_exchange(reference, day, entity):
    """Recheck the local exchange original even when it is only a benchmark."""
    proof = reference["benchmark"]
    origin = proof.get("origins", {}).get(entity, proof)
    try:
        original = proof["exchange_rows"][entity]
        clock = proof["clocks"][entity]
        row, measures = _exchange_close(original)
        validate_observation(row)
        quote = row["payload"]
        if (row["source"] != origin["source"] or _source_id(row["source"]) != _source_id(origin["upstream"])
                or entity != row["entity_id"] or entity != quote["entity_id"]
                or quote["batch_id"] != reference["batch_id"] or quote["trade_date"] != day
                or any(parse_timestamp(clock[k]) != parse_timestamp(row[k]) for k in ("source_time", "received_time"))
                or _price(quote["close_cny_unadjusted"]) != _price(reference["closes"][entity])
                or _price(quote["reference_close_cny"]) != _price(reference["reference_closes"][entity])):
            raise ValueError("逐股核价原表与来源、证券、时点或价格冲突")
        return measures
    except (KeyError, TypeError, AttributeError, ArithmeticError) as exc:
        raise ValueError("独立收盘原表字段缺失或类型不符") from exc


def verify_daily(reference, observations, *, require_independent=False):
    """Return verified v0 observations and associated native measurements by identity."""
    return verified_close(reference, observations, require_independent=require_independent)[0]


def verified_close(reference, observations, *, require_independent):
    """Keep independent checks separate. Never synthesize missing main-source facts."""
    basic = {"session_close", "as_of", "source", "batch_id", "closes", "reference_closes"}
    origins = {"quote_origin", "benchmark"}
    if not isinstance(reference, dict) or set(reference) not in (basic, basic | origins):
        raise ValueError("核对基准字段不完整或多余")
    try:
        end = parse_timestamp(reference["session_close"])
        cutoff = parse_timestamp(reference["as_of"])
    except ValueError as exc:
        raise ValueError("核对基准的时间格式有误") from exc
    if not end <= cutoff <= datetime.now(timezone.utc):
        raise ValueError("核验时点早于收盘或晚于当前时间")
    day = end.astimezone(CHINA).date().isoformat()
    if "benchmark" in reference:
        _verify_origins(reference, day, end, cutoff)
    elif require_independent:
        raise ValueError("缺少独立核价来源与原始证据，只能核对价格字段")
    batch = reference["batch_id"]
    if not isinstance(batch, str) or not batch or not batch.isprintable() or batch.strip() != batch:
        raise ValueError("核对基准缺少有效批次")
    expected = reference["closes"]
    prior = reference["reference_closes"]
    if (not isinstance(expected, dict) or not expected or not isinstance(prior, dict)
            or prior.keys() != expected.keys()):
        raise ValueError("基准收盘价和参考前收须覆盖相同的非空证券集合")
    if not isinstance(observations, list):
        raise ValueError("待核对行情必须是数组")
    proofs = reference.get("benchmark", {})
    checks = {}
    if "exchange_rows" in proofs:
        if ("clocks" not in proofs or not isinstance(proofs["exchange_rows"], dict)
                or proofs["exchange_rows"].keys() != expected.keys()):
            raise ValueError("独立原表须覆盖同一批证券与核价时刻")
        checks = {k: _independent_exchange(reference, day, k) for k in expected}
    verified = {}
    primary = reference.get("quote_origin", {})
    for record in observations:
        row, measures = record, {}
        origin = primary
        if "origins" in primary:
            if not isinstance(record, dict) or not isinstance(record.get("entity_id"), str):
                raise ValueError("分组原件缺少证券身份")
            origin = primary["origins"].get(record["entity_id"])
            if origin is None:
                raise ValueError("分组原件证券不在本批范围")
        if isinstance(record, dict) and "raw_close" in record:
            try:
                row, measures = _exchange_close(record)
            except (KeyError, TypeError, AttributeError, ArithmeticError) as exc:
                raise ValueError("收盘原表字段缺失或类型不符") from exc
            if ("quote_origin" in reference and
                    _source_id(origin["upstream"]) != _source_id(row["source"])):
                raise ValueError("收盘原表上游不符")
        try:
            validate_observation(row)
        except ValueError as exc:
            raise ValueError("行情数据包字段、状态或时间有误") from exc
        if row["quality"] != "available" or row["source"] != origin.get("source", reference["source"]):
            raise ValueError("行情不可用或来源不符")
        key = row["entity_id"]
        quote = row["payload"]
        if quote.keys() != QUOTE_FIELDS:
            raise ValueError("日线字段不完整或含未核对字段")
        if quote["batch_id"] != batch or quote["trade_status"] != "traded":
            raise ValueError("行情批次不符或交易状态未确认正常成交")
        if not STOCK.fullmatch(key) or key not in expected or key != quote.get("entity_id"):
            raise ValueError("证券身份不符")
        if key in verified:
            raise ValueError("同一证券重复返回")
        source_time = parse_timestamp(row["source_time"])
        if quote["trade_date"] != day or source_time.astimezone(CHINA).date().isoformat() != day:
            raise ValueError("行情交易日不符")
        if source_time < end or parse_timestamp(row["received_time"]) > cutoff:
            raise ValueError("源端时刻早于收盘或接收时刻晚于核验时点")
        if _price(quote["reference_close_cny"]) != _price(prior[key]):
            raise ValueError("当日适用参考前收不符")
        if _price(quote["close_cny_unadjusted"]) != _price(expected[key]):
            raise ValueError("不复权收盘价不符")
        verified[key] = row, measures
    if verified.keys() != expected.keys():
        raise ValueError("缺少应返回的证券")
    return verified, checks


def main():
    parser = argparse.ArgumentParser(description="离线核对一批 A 股不复权收盘价与当日参考前收")
    parser.add_argument("reference", type=Path, help="独立核对基准 JSON")
    parser.add_argument("observations", type=Path, help="待验行情 JSON")
    args = parser.parse_args()
    try:
        verify_daily(_load(args.reference), _load(args.observations))
    except (OSError, UnicodeError, json.JSONDecodeError, ArithmeticError, RecursionError):
        print("无法核对，请检查文件、时间及 JSON 格式。", file=sys.stderr)
        return 1
    except ValueError as exc:
        print(f"核对失败：{exc}", file=sys.stderr)
        return 1
    print("收盘价与参考前收字段一致。此项核对不能证明上游独立、授权、日历真实性或实时性。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
