"""TickFlow official quote candidate. Vendor timestamp is NOT an exchange clock.

The existing Reader owns authorization, transport, quota and first receipt;
only a private display hint is produced, never a v0 trade or benchmark.
"""
from datetime import datetime, timedelta, timezone
from fractions import Fraction
from hashlib import sha256
from pathlib import Path

from tools.verify_daily import CHINA, _in_units, _reported_number, _price
from .facts import _check, _scheduled_closure, _utc
from .collection_state import private_read
from .quote_rows import _STOCK, _basic_price, _basic_range, _summary
from .session import market_phase, phase_end

URL = "https://api.tickflow.org/v1/quotes"


def validate_settings(plan):
    opts = plan["tickflow_api"]
    _check(isinstance(opts, dict) and opts.keys() == {"key_file"}
           and isinstance(opts["key_file"], str) and Path(opts["key_file"]).is_absolute(),
           "TickFlow 须配置本人私有密钥文件")


def credential(plan):
    secret = private_read(plan["tickflow_api"]["key_file"]).decode("ascii").rstrip("\r\n")
    _check(0 < len(secret) <= 4096 and all(32 < ord(c) < 127 for c in secret), "TickFlow 私有凭据无效")
    return secret


def query_for(entities):
    # The existing optional observation lane selects a single missing symbol.
    # No universe or unconstrained batch, even if vendor offers that API.
    _check(isinstance(entities, list) and len(entities) == 1
           and isinstance(entities[0], str) and _STOCK.fullmatch(entities[0]),
           "TickFlow 观察须指定一只沪深证券")
    key, = entities
    return {"symbols": key[-6:] + "." + key[:2]}


def read_quote(body, raw, received, day, *, entity, stock):
    _check(isinstance(body, dict) and body.keys() == {"data"}
           and isinstance(body["data"], list) and len(body["data"]) == 1
           and received.astimezone(CHINA).date().isoformat() == day
           and not _scheduled_closure(received.astimezone(CHINA).date()), "TickFlow 回包或交易日无效")
    row, = body["data"]
    required = {"symbol", "region", "last_price", "prev_close", "open", "high", "low", "volume",
                "amount", "timestamp"}
    _check(isinstance(row, dict) and row.keys() - {"ext", "session"} == required
           and row["symbol"] == query_for([entity])["symbols"] and row["region"] == "CN"
           and row.get("session") in (None, "regular"), "TickFlow 标的或行情状态不符")
    stamp = row["timestamp"]
    _check(type(stamp) is int and 0 <= stamp <= (received - datetime(1970, 1, 1, tzinfo=timezone.utc))
           // timedelta(milliseconds=1), "TickFlow 时间戳缺失或未来")
    at = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=stamp)
    phase = market_phase(received)
    _check(at.astimezone(CHINA).date().isoformat() == day and phase in ("上午连续竞价", "下午连续竞价")
           and market_phase(at) == phase and received - at < timedelta(seconds=60),
           "TickFlow 报告时刻跨日、跨阶段或过旧")
    # The documented prev_close is still only a vendor value. Compare the
    # approved master applicable reference rather than silently correcting it.
    price, prior = _basic_price(row["last_price"], row["prev_close"], stock)
    lots = _in_units(_reported_number(row["volume"]), 1)
    result = _summary(stock, entity, price, prior, lots)
    cash = _price(_reported_number(row["amount"]))
    _basic_range(row["low"], row["high"], row["open"], price, stock, lots, cash)
    ext = row.get("ext")
    if ext is not None:
        _check(isinstance(ext, dict) and ext.get("type") == "cn_equity"
               and ext.keys() <= {"type", "name", "change_pct", "change_amount", "amplitude", "turnover_rate"}
               and ext.get("name") in (None, stock["name"]), "TickFlow 扩展标识不符")
        if ext.get("change_amount") is not None:
            _check(Fraction(_reported_number(ext["change_amount"])) == Fraction(price) - Fraction(prior),
                   "TickFlow 涨跌额不一致")
        if ext.get("change_pct") is not None:
            change = (Fraction(price)/Fraction(prior)-1)*100
            _check(abs(Fraction(_reported_number(ext["change_pct"]))*100-change) <= Fraction(1, 200),
                   "TickFlow 涨跌幅小数口径不一致")
        if ext.get("turnover_rate") is not None:
            turn = _reported_number(ext["turnover_rate"]) * 100
            _check(turn >= 0, "TickFlow 换手率无效")
            result["turnover_pct"] = str(turn)
    return dict(result, trade_date=day, source="TickFlow", version="v1",
                amount_cny=str(cash), vendor_time=_utc(at), received_time=_utc(received),
                origin=sha256(raw).hexdigest(),
                pct_basis="按名册适用前收和观察现价计算",
                display_until=_utc(min(phase_end(received), received+timedelta(seconds=30),
                                       at+timedelta(seconds=60))))
