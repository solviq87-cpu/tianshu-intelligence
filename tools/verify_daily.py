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

from contracts.observation import parse_timestamp, validate_observation

CHINA = timezone(timedelta(hours=8))
# Strict projection for the comparison only. Never discard a source conflict
# when projecting the richer business snapshot into this format.
QUOTE_FIELDS = {
    "batch_id", "entity_id", "trade_date", "trade_status",
    "close_cny_unadjusted", "reference_close_cny",
}
STOCK = re.compile(r"(?:SH|SZ|BJ):stock:[0-9]{6}")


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


def _price(value):
    if type(value) not in (int, Decimal) or not Decimal(value).is_finite() or value <= 0:
        raise ValueError("收盘价与参考前收必须是有限正数")
    number = Decimal(value)
    if abs(number.as_tuple().exponent) > 256 or number.adjusted() > 256:
        raise ValueError("报价超出可精确核对范围")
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


def daily_measures(record):
    """Map supplied close evidence only. Never fetch or infer missing trades."""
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


def _verify_origins(reference, day, end, cutoff):
    primary, other = reference["quote_origin"], reference["benchmark"]
    common = {"upstream", "evidence_ref"}
    if (not isinstance(primary, dict) or primary.keys() != common
            or not isinstance(other, dict) or other.keys() != common | {
                "source", "batch_id", "trade_date", "source_time", "received_time", "known_at"}):
        raise ValueError("行情或独立核价来源字段缺失或多余")
    primary_ids = {normalized_id(reference["source"]), normalized_id(primary["upstream"])}
    other_ids = {normalized_id(other["source"]), normalized_id(other["upstream"])}
    if primary_ids & other_ids:
        raise ValueError("行情与核价基准为同源或共用上游")
    if (normalized_id(primary["evidence_ref"]) == normalized_id(other["evidence_ref"])
            or normalized_id(reference["batch_id"]) == normalized_id(other["batch_id"])):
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


def verify_daily(reference, observations, *, require_independent=False):
    """Compare one close batch. Only field checks may omit the two origins."""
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
    seen = set()
    for row in observations:
        try:
            validate_observation(row)
        except ValueError as exc:
            raise ValueError("行情数据包字段、状态或时间有误") from exc
        if row["quality"] != "available" or row["source"] != reference["source"]:
            raise ValueError("行情不可用或来源不符")
        key = row["entity_id"]
        quote = row["payload"]
        if quote.keys() != QUOTE_FIELDS:
            raise ValueError("日线字段不完整或含未核对字段")
        if quote["batch_id"] != batch or quote["trade_status"] != "traded":
            raise ValueError("行情批次不符或交易状态未确认正常成交")
        if not STOCK.fullmatch(key) or key not in expected or key != quote.get("entity_id"):
            raise ValueError("证券身份不符")
        if key in seen:
            raise ValueError("同一证券重复返回")
        seen.add(key)
        source_time = parse_timestamp(row["source_time"])
        if quote["trade_date"] != day or source_time.astimezone(CHINA).date().isoformat() != day:
            raise ValueError("行情交易日不符")
        if source_time < end or parse_timestamp(row["received_time"]) > cutoff:
            raise ValueError("源端时刻早于收盘或接收时刻晚于核验时点")
        if _price(quote["reference_close_cny"]) != _price(prior[key]):
            raise ValueError("当日适用参考前收不符")
        if _price(quote["close_cny_unadjusted"]) != _price(expected[key]):
            raise ValueError("不复权收盘价不符")
    if seen != expected.keys():
        raise ValueError("缺少应返回的证券")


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
