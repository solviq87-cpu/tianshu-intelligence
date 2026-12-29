"""Offline comparison of one A-share close batch with independent evidence."""

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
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
    return value


def verify_daily(reference, observations):
    """Compare a single completed session. Trust the external reference, never infer it."""
    if not isinstance(reference, dict) or set(reference) != {
        "session_close", "as_of", "source", "batch_id", "closes", "reference_closes"
    }:
        raise ValueError("核对基准字段不完整或多余")
    try:
        end = parse_timestamp(reference["session_close"])
        cutoff = parse_timestamp(reference["as_of"])
    except ValueError as exc:
        raise ValueError("核对基准的时间格式有误") from exc
    if not end <= cutoff <= datetime.now(timezone.utc):
        raise ValueError("核验时点早于收盘或晚于当前时间")
    day = end.astimezone(CHINA).date().isoformat()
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
    print("收盘价与参考前收均与给定基准一致。未验证授权、日历真实性或实时性。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
