"""Financial-API binding for the existing Reader and its one durable quota journal."""
from datetime import time, timedelta
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _source_id
from . import ths
from .archive import _utc
from .collection import RequestPending, _replace, private_read
from .pipeline import _canonical, _check, _fingerprint
from .session import market_phase

HOST = urlsplit(ths.BASE).hostname
ENDPOINTS = dict(daily=ths.BASE + "prices/historical-batch", primary=ths.BASE + "prices/snapshot",
                 auction=ths.BASE + "auction/snapshot")


def native_route(plan, name):
    return plan["routes"].get(name, {}).get("url") == ENDPOINTS[name]


def validate_routes(plan):
    opts = plan["financial_api"]
    _check(opts.keys() == {"key_file", "valid_seconds", "auction"}
           and isinstance(opts["key_file"], str) and Path(opts["key_file"]).is_absolute()
           and type(opts["valid_seconds"]) is int and 0 < opts["valid_seconds"] <= 86400
           and type(opts["auction"]) is bool, "须指定私有密钥文件、时效和竞价许可")
    daily = native_route(plan, "daily")
    live = native_route(plan, "primary")
    _check((daily or live) and (live or not opts["auction"]), "同花顺路由不符")
    if live:
        _check(plan["intraday"]["refresh"]["batch_size"] == 1,
               "快照仅有批次最新时刻，盘中按单股核实")
    for name, route in plan["routes"].items():
        if name in ("primary", "daily") and native_route(plan, name):
            _check(route["source"] == route["upstream"] == HOST and route["min_interval_ms"] > 0,
                   "同花顺须共用同一来源、上游及正请求间隔")
        else:
            _check(HOST not in {_source_id(route[k]) for k in ("source", "upstream")}
                   and (urlsplit(route["url"]).hostname or "").rstrip(".") != HOST,
                   "同一平台不可作为独立补证、核价或备用")
    return daily


def credential(plan):
    secret = private_read(plan["financial_api"]["key_file"]).decode("ascii").rstrip("\r\n")
    _check(0 < len(secret) <= 4096 and all(32 < ord(c) < 127 for c in secret), "私有密钥格式无效")
    return secret


def _fetch(reader, route, kind, entities, phase=None, **options):
    url, query = ths.request(kind, entities, reader.day, **options)
    mode = "intraday" if phase else "daily"
    status, body, received, raw = reader._read_route(route, mode, {"phase": phase},
                                                      native=(urlsplit(url), query))
    usage = reader.state["budgets"][HOST]
    try:
        packet = ths.parse(kind, entities, reader.day, status, body, received, **options)
    except ths.ServiceError as error:
        if error.reason in ("daily_limited", "denied", "invalid"):
            usage["paused"] = error.reason
        elif error.reason == "rate_limited":
            usage["retry_at"] = _utc(received + timedelta(seconds=reader.plan["retry_seconds"]))
        reader.save()
        if error.reason in ("rate_limited", "daily_limited"):
            raise ConnectionRefusedError() from None
        if error.reason == "unavailable":
            raise ConnectionError("来源暂不可用") from None
        raise
    if phase:
        _check(market_phase(received) == phase, "盘中阶段已变化")
    return packet, received, raw


def session_prices(reader, entities, phase):
    opts = reader.plan["financial_api"]
    _check(len(entities) == 1, "快照须逐股核时")
    entity, = entities
    continuous = phase in ("上午连续竞价", "下午连续竞价")
    if not continuous:
        if not opts["auction"] or phase not in ("开盘竞价可撤单", "开盘竞价不可撤单", "开盘撮合"):
            return []
        stage = "final" if phase == "开盘撮合" else "live"
        latest = reader.state.setdefault("auction", {})
        if stage == "final" and latest.get(entity, {}).get("final"):
            return []
        packet, received, raw = _fetch(reader, "primary", "auction", entities, phase, stage=stage)
    else:
        packet, received, raw = _fetch(reader, "primary", "snapshot", entities, phase)
    digest = sha256(raw).hexdigest()
    # Preserve the private original without storing the request header or URL.
    _replace(reader.path.with_name(reader.path.name + "." + reader.day + "." + digest), raw)
    if not continuous:
        # The provider exposes assembly time only. A final receipt is not
        # evidence of an official matching instant. Leave the price slot open.
        latest[entity] = dict(at=_utc(received), digest=digest, stage=stage, status=packet["data_status"],
                              final=stage == "final" and packet["auction_phase"] == "final"
                              and packet["data_status"] == "ready" and bool(packet["items"]))
        reader.save()
        return []
    if not packet["items"]:
        return []
    item, = packet["items"]
    if not item["source_time"] or not item["volume_shares"] or not item["amount_cny"]:
        return []
    stamp = parse_timestamp(item["source_time"])
    _check(market_phase(stamp) == phase, "快照不是本交易阶段的成交")
    end = min(stamp + timedelta(seconds=opts["valid_seconds"]), parse_timestamp(reader.plan["valid_until"]))
    if received >= end:
        return []
    payload = dict(entity_id=entity, trade_date=reader.day, batch_id=reader.plan["batch_id"],
                   upstream=HOST, evidence_ref=digest, valid_until=_utc(end), phase=phase, kind="trade",
                   reference_close_cny=item["reference_close_cny"],
                   price_cny_unadjusted=item["price_cny_unadjusted"])
    return [dict(schema_version=0, source=HOST, entity_id=entity, quality="available",
                 received_time=_utc(received), source_time=item["source_time"], payload=payload)]


def _closing_part(reader, kind, entities):
    options = {"batch": True} if kind == "daily" else {}
    key = "ths-" + _fingerprint([kind, entities])
    def load():
        packet, at, raw = _fetch(reader, "daily", kind, entities, **options)
        return key, packet, at, raw

    def verify(packet, at):
        if key in reader.state["receipts"]:
            packet = ths.parse(kind, entities, reader.day, 200, packet, at, **options)
        _check(not packet["missing"] and not packet["empty"] and len(packet["items"]) == len(entities),
               "收盘原件缺股，暂停本批")
        for item in packet["items"]:
            _check(item["trade_date"] == reader.day and item["volume_shares"] and item["amount_cny"],
                   "收盘日期或量额缺失")
            if kind == "snapshot":
                _check(item["source_time"] and parse_timestamp(item["source_time"]).astimezone(CHINA).time()
                       >= time(15) and item["reference_close_cny"], "缺同日收盘快照时刻或适用前收")
        return {r["entity_id"]: r for r in packet["items"]}
    return reader.once(key, verify, load=load)


def _stock(reader, ev, bar, tick, origin):
    key = ev["entity_id"]
    _check(tick["price_cny_unadjusted"] == bar["close_cny_unadjusted"] and
           all(tick[k] is not None and tick[k] == bar[k]
               for k in ("open_cny", "high_cny", "low_cny", "volume_shares", "amount_cny")),
           "日线与收盘快照价格或量额冲突")
    _check(ev.get("amount", tick["amount_cny"]) == tick["amount_cny"]
           and ev.get("amount_unit", "CNY") == "CNY", "补充依据的成交额口径冲突")
    ev.update(amount=tick["amount_cny"], amount_unit="CNY")
    prices = dict(open=tick["open_cny"], high=tick["high_cny"], low=tick["low_cny"],
                  close=tick["price_cny_unadjusted"], volume=tick["volume_shares"])
    common = dict(entity_id=key, batch_id=reader.plan["batch_id"], trade_date=reader.day)
    # Use the individually timed snapshot, not the bar date or an assembly time.
    packet = dict(schema_version=0, entity_id=key, source=HOST, quality="available",
                  source_time=tick["source_time"], received_time=tick["received_time"])
    if "bar" in ev:
        _check(all(ev["bar"]["payload"][k] == v for k, v in prices.items()), "补充日线与原件冲突")
    else:
        ev["bar"] = dict(packet, payload=dict(common, **prices, upstream=HOST, evidence_ref=origin,
                         price_basis="unadjusted", volume_unit="share", currency="CNY",
                         known_at=tick["received_time"]))
    return dict(packet, payload=dict(common, trade_status="traded", close_cny_unadjusted=prices["close"],
                                     reference_close_cny=tick["reference_close_cny"]))


def daily_quote(reader, securities):
    """Use one approved data leg, without ever using it as its own benchmark."""
    entities = sorted(securities)
    bars, ticks = {}, {}
    try:
        for i in range(0, len(entities), 10):
            bars.update(_closing_part(reader, "daily", entities[i:i+10]))
        for key in entities:
            ticks.update(_closing_part(reader, "snapshot", [key]))
    except RequestPending:
        raise
    except (ConnectionError, TimeoutError):
        if ("daily_fallback" in reader.plan["routes"]
                and not any(k.startswith("ths-") for k in reader.state["receipts"])):
            return reader._read_route("daily_fallback", "daily", {})
        raise

    def inputs(data, at):
        snapshot = data["snapshot"]
        _check(data.keys() == {"snapshot"} and "observations" not in snapshot
               and snapshot["market"]["source"] == reader.plan["routes"]["daily_inputs"]["source"]
               and len(snapshot["evidence"]) == len(entities)
               and {e["entity_id"] for e in snapshot["evidence"]} == set(entities),
               "补充依据名册或来源异常")
        origin = _fingerprint({k: v for k, v in reader.state["receipts"].items() if k.startswith("ths-")})
        snapshot["observations"] = [_stock(reader, ev, bars[ev["entity_id"]], ticks[ev["entity_id"]], origin)
                                    for ev in snapshot["evidence"]]
        return dict(snapshot=snapshot, quote_origin=dict(upstream=HOST, evidence_ref=origin)), at
    quote, received = reader.once("daily_inputs", inputs)
    return "daily", quote, received, _canonical(quote).encode()
