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
        raise ValueError("收盘价必须是有限正数")
    return value


def verify_daily(reference, observations):
    """Compare a single completed session. Trust the external reference, never infer it."""
    if not isinstance(reference, dict) or set(reference) != {
        "session_close", "as_of", "source", "closes"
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
    expected = reference["closes"]
    if not isinstance(expected, dict) or len(expected) < 2:
        raise ValueError("需要至少两只不同证券的独立收盘价")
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
        if not STOCK.fullmatch(key) or key not in expected or key != quote.get("entity_id"):
            raise ValueError("证券身份不符")
        if key in seen:
            raise ValueError("同一证券重复返回")
        seen.add(key)
        if quote.get("trade_date") != day:
            raise ValueError("行情交易日不符")
        if (parse_timestamp(row["source_time"]) < end
                or parse_timestamp(row["received_time"]) > cutoff):
            raise ValueError("源端时刻早于收盘或接收时刻晚于核验时点")
        if _price(quote.get("close_cny_unadjusted")) != _price(expected[key]):
            raise ValueError("不复权收盘价不符")
    if seen != expected.keys():
        raise ValueError("缺少应返回的证券")


def main():
    parser = argparse.ArgumentParser(description="离线核对一批 A 股不复权日线收盘价")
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
    print("日线与给定基准一致。未验证来源授权、日历真实性或实时性。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
