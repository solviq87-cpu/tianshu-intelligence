"""Financial-API binding for the existing Reader and its one durable quota journal."""
from bisect import bisect_left
from datetime import datetime, time, timedelta
from fractions import Fraction
from hashlib import sha256
from pathlib import Path
from urllib.parse import urlsplit

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _source_id, daily_measures
from .facts import _canonical, _check, _fingerprint, _text, _utc, traded_scope
from . import ths, ths_market, ths_signals, ths_news, ths_dumps
from .ths_dump_store import needs_increment, read_day
from .collection_state import RequestPending, _replace, private_read
from .session import market_phase, phase_end

HOST = urlsplit(ths.BASE).hostname
_AFTER_HOURS_START = "2026-07-06"
ENDPOINTS = dict(daily=ths.BASE + "prices/historical-batch", primary=ths.BASE + "prices/snapshot",
                 auction=ths.BASE + "auction/snapshot")


ENDPOINTS.update(ths_dumps.ENDPOINTS)
_SUPPLY = {k: module for module in (ths_market, ths_signals, ths_news) for k in module.ENDPOINTS}
ENDPOINTS.update({k: "https://" + HOST + m.ENDPOINTS[k] for k, m in _SUPPLY.items()})


def _queries(opts, now):
    """Resolve dates once for the local session. Never discover an unapproved page."""
    day = now.astimezone(CHINA).date()
    midnight = datetime.combine(day, time.min, CHINA)
    dates = {"$day": day.isoformat(), "$midnight_ms": (midnight-ths._EPOCH)//ths._MS,
             "$compact_day": day.strftime("%Y%m%d")}
    result = {}
    for entry in opts.get("supplements", []):
        _check(isinstance(entry, dict) and entry.keys() == {"kind", "params", "evidence_ref"}
               and isinstance(entry["params"], dict) and _text(entry["evidence_ref"])
               and isinstance(entry["kind"], str) and entry["kind"] in _SUPPLY,
               "补充路由、许可或参数不符")
        kind = entry["kind"]
        module = _SUPPLY[kind]
        params = {k: dates.get(v, v) if isinstance(v, str) else v for k, v in entry["params"].items()}
        kwargs = {"now": now} if module is ths_market else {}
        query = module.request(kind, params, **kwargs)
        key = "proof-" + _fingerprint([kind, query])
        _check(key not in result, "重复补充请求")
        result[key] = kind, query
    return result


def native_route(plan, name):
    return plan["routes"].get(name, {}).get("url") == ENDPOINTS[name]


def validate_routes(plan):
    opts = plan["financial_api"]
    _check(opts.keys() - {"supplements", "market_dumps"} == {"key_file", "valid_seconds", "auction"}
           and isinstance(opts["key_file"], str) and Path(opts["key_file"]).is_absolute()
           and type(opts["valid_seconds"]) is int and 0 < opts["valid_seconds"] <= 86400
           and type(opts["auction"]) is bool, "须指定私有密钥文件、时效和竞价许可")
    daily = native_route(plan, "daily")
    live = native_route(plan, "primary")
    _check((daily or live) and (live or not opts["auction"]), "同花顺路由不符")
    if "market_dumps" in opts:
        _check(daily, "导出仅可用于已授权同花顺日线路由")
        ths_dumps.validate(opts["market_dumps"])
    if "supplements" in opts:
        _check(daily and isinstance(opts["supplements"], list) and opts["supplements"]
               and len(opts["supplements"]) <= plan["routes"]["daily"]["daily_limit"],
               "仅可逐项启用预算内的日线补证")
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


def _fetch(reader, route, kind, entities, phase=None, *, sweep_at=None, **options):
    url, query = ths.request(kind, entities, reader.day, **options)
    def parse(status, body, at):
        return ths.parse(kind, entities, reader.day, status, body, at, **options)
    return _authorized(reader, route, url, query, parse, phase, sweep_at=sweep_at, entities=entities)


def _authorized(reader, route, url, query, parse, phase=None, *, sweep_at=None, entities=None, observation=False):
    mode = "intraday" if phase else "daily"
    status, body, received, raw = reader._read_route(route, mode, {"phase": phase, "entity_id": entities,
                                                     "market_observation": observation},
                                                      native=(urlsplit(url), query), sweep_at=sweep_at)
    usage = reader.state["budgets"][HOST]
    try:
        packet = parse(status, body, received)
    except ths.ServiceError as error:
        if error.reason in ("daily_limited", "denied", "invalid"):
            usage["paused"] = error.reason
        elif error.reason == "rate_limited":
            due = received + timedelta(seconds=reader.plan["retry_seconds"])
            if usage.get("retry_at"):
                due = max(due, parse_timestamp(usage["retry_at"]))
            usage["retry_at"] = _utc(due)
        reader.save()
        if error.reason in ("rate_limited", "daily_limited"):
            raise ConnectionRefusedError() from None
        if error.reason == "unavailable":
            raise ConnectionError("来源暂不可用") from None
        raise
    if phase:
        _check(market_phase(received) == phase, "盘中阶段已变化")
    return packet, received, raw


def _supplement(reader, key, kind, query):
    # Supplementary news may contain HTML, full text or enriched content
    # outside the approved fields. Retain only mapped facts and a hash.
    module = _SUPPLY[kind]

    def parse(status, body, at):
        data = ths._envelope(status, body, items=False)
        return module.parse(kind, query, data, at)

    def load():
        result, received, raw = _authorized(reader, "daily", ENDPOINTS[kind], query, parse)
        receipt = dict(kind=kind, result=result, at=_utc(received), request=key,
                       digest=sha256(raw).hexdigest())
        encoded = _canonical(receipt).encode()
        _check(b"presigned_url" not in encoded.lower() and b"x-amz-signature" not in encoded.lower(),
               "拒绝保存下载凭据")
        return key, receipt, received, encoded

    def verify(receipt, at):
        _check(receipt["kind"] == kind and receipt["at"] == _utc(at) and receipt["request"] == key,
               "补证路由或收件时刻不符")
        result = receipt["result"]
        if kind == "index-snapshot" and any(row["source_time"] for row in result["items"]):
            # Older mapped supplements kept no response count. A missing
            # denominator cannot retrospectively certify an individual clock.
            _check(ths._single_snapshot(result["items"], result.get("total"), query["thscodes"].split(","))
                   and result["items"][0]["source_time"] == result["ready_time"], "指数快照时点归属不明")
        return module, kind, result

    return reader.once(key, verify, load=load)


def auction_receipt(reader, entity):
    """Expose only the local spending cursor, never an exchange price or time."""
    entry = reader.state.get("auction", {}).get(entity)
    return (parse_timestamp(entry["at"]), entry["final"]) if entry else None


def session_prices(reader, entities, phase, *, sweep_at=None):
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
        packet, received, raw = _fetch(reader, "primary", "snapshot", entities, phase, sweep_at=sweep_at)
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
    end = min(stamp + timedelta(seconds=opts["valid_seconds"]), parse_timestamp(reader.plan["valid_until"]),
              phase_end(stamp))
    if received >= end:
        return []
    detail = dict(name=item.get("name"), volume=item["volume_shares"], volume_unit="share",
                  amount=item["amount_cny"], amount_unit="CNY")
    detail.update({k: item[k] for k in ("open_cny", "high_cny", "low_cny") if item[k] is not None})
    payload = dict(entity_id=entity, trade_date=reader.day, batch_id=reader.plan["batch_id"],
                   trade_detail=detail,
                   upstream=HOST, evidence_ref=digest, valid_until=_utc(end), phase=phase, kind="trade",
                   reference_close_cny=item["reference_close_cny"],
                   price_cny_unadjusted=item["price_cny_unadjusted"])
    return [dict(schema_version=0, source=HOST, entity_id=entity, quality="available",
                 received_time=_utc(received), source_time=item["source_time"], payload=payload)]


def _part_key(kind, entities):
    return "ths-" + _fingerprint([kind, entities])


def _early_total(stamp):
    return bool(stamp) and parse_timestamp(stamp).astimezone(CHINA).time() < time(15, 30)


def _unfinished_bar(stamp, day):
    # An explicit intraday group time survives in ready_time even when the
    # parser cannot assign a close time. Only midnight denotes a date alone.
    if stamp is None:
        return False
    at = parse_timestamp(stamp).astimezone(CHINA).time()
    return time.min < at < (time(15, 30) if day >= _AFTER_HOURS_START else time(15))


def _closing_part(reader, kind, entities, *, replay=False, timed_bar=None):
    options = {"batch": True} if kind == "daily" else {}
    key = _part_key(kind, entities)
    _check(not replay or key in reader.state["receipts"], "缺少收盘首收原件")
    def load():
        packet, at, raw = _fetch(reader, "daily", kind, entities, **options)
        return key, packet, at, raw

    def verify(packet, at):
        if key in reader.state["receipts"]:
            packet = ths.parse(kind, entities, reader.day, 200, packet, at, **options)
        rows = {r["entity_id"]: r for r in packet["items"]}
        gaps = set(packet["missing"]) | set(packet["empty"])
        _check(rows and len(rows) == len(packet["items"]) and rows.keys() == set(entities) - gaps,
               "收盘原件为空或证券范围冲突")
        last = "close_cny_unadjusted" if kind == "daily" else "price_cny_unadjusted"
        required = ("open_cny", "high_cny", "low_cny", last, "volume_shares", "amount_cny")
        for item in packet["items"]:
            _check(item["trade_date"] == reader.day and item["volume_shares"] != 0 and item["amount_cny"] != 0,
                   "收盘日期或量额无效")
            if kind == "snapshot":
                _check(item["source_time"] and parse_timestamp(item["source_time"]).astimezone(CHINA).time()
                       >= time(15) and item["reference_close_cny"], "缺同日收盘快照时刻或适用前收")
                if timed_bar and reader.day >= _AFTER_HOURS_START and _early_total(item["source_time"]):
                    _check(timed_bar(item["entity_id"]), "日线只有日期，须等待全日收盘快照")
            # Do not pin an unfinished bar for the rest of the day. Keep valid
            # siblings and let the ordinary gap request fetch just this stock.
            # An auction snapshot may still be paired with a timed final bar.
            if (any(item[k] is None for k in required)
                    or kind == "daily" and _unfinished_bar(item["ready_time"], reader.day)):
                del rows[item["entity_id"]]
        _check(rows, "收盘四价或量额缺失，或日线尚未就绪")
        return rows
    return reader.once(key, verify, load=load)


def _scope(reader, data, entities):
    """Pin a documented definition of turnover, never infer it from equal numbers."""
    scope = data.get("trading_scope")
    if scope is None and reader.day < _AFTER_HOURS_START:
        return None
    fields = {"trade_date", "batch_id", "upstream", "daily", "snapshot", "evidence_ref"}
    _check(isinstance(scope, dict) and scope.keys() - {"after_hours_shares"} == fields
           and scope["trade_date"] == reader.day and scope["batch_id"] == reader.plan["batch_id"]
           and scope["upstream"] == HOST and _text(scope["evidence_ref"])
           and scope["daily"] == "full_day" and scope["snapshot"] in ("auction", "full_day"),
           "待核同日全日量额及快照统计范围")
    if scope["snapshot"] == "auction":
        shares = scope.get("after_hours_shares")
        _check(isinstance(shares, dict) and shares.keys() == set(entities)
               and all(type(n) is int and 0 <= n < 2**53 for n in shares.values()),
               "缺少逐股盘后实际成交股数")
    else:
        _check("after_hours_shares" not in scope, "全日量额不能重复添加盘后成交")
    return scope


def _stock(reader, ev, bar, tick, origin, scope):
    key = ev["entity_id"]
    _check(tick.get("name") in (None, ev["name"]), "快照证券简称与当日名册不符")
    _check(tick["price_cny_unadjusted"] == bar["close_cny_unadjusted"] and
           all(tick[k] is not None and tick[k] == bar[k]
               for k in ("open_cny", "high_cny", "low_cny")), "日线与收盘快照四价冲突")
    volume, amount = bar["volume_shares"], bar["amount_cny"]
    total = tick
    if scope and scope["snapshot"] == "auction":
        # Only compare the two disclosed, non-overlapping parts with a timed
        # final bar. Never infer shares or yuan from a displayed difference.
        total = bar
        _check(bar.get("source_time") and "amount_parts" in ev, "缺全日量额时点或竞价盘后分项")
        parts = ev["amount_parts"]
        shares = scope["after_hours_shares"][key]
        _check(daily_measures(ev)[0] == amount and parts["auction_cny"] == tick["amount_cny"]
               and Fraction(parts["after_hours_cny"]) == Fraction(tick["price_cny_unadjusted"]) * shares
               and tick["volume_shares"] + shares == volume, "竞价和盘后分项与日线量额冲突")
    else:
        _check(volume == tick["volume_shares"] and amount == tick["amount_cny"],
               "收盘快照和日线同口径量额冲突")
    if scope:
        _check(not _early_total(total["source_time"]) and not _early_total(bar.get("source_time")),
               "全日量额早于盘后固定价格交易结束")
    _check(ev.get("amount", amount) == amount and ev.get("amount_unit", "CNY") == "CNY",
           "补充依据的成交额口径冲突")
    ev.update(amount=amount, amount_unit="CNY")
    prices = dict(open=tick["open_cny"], high=tick["high_cny"], low=tick["low_cny"],
                  close=tick["price_cny_unadjusted"], volume=volume)
    common = dict(entity_id=key, batch_id=reader.plan["batch_id"], trade_date=reader.day)
    # Use the individually timed snapshot, not the bar date or an assembly time.
    packet = dict(schema_version=0, entity_id=key, source=HOST, quality="available",
                  source_time=tick["source_time"], received_time=tick["received_time"])
    if "bar" in ev:
        _check(all(ev["bar"]["payload"][k] == v for k, v in prices.items()), "补充日线与原件冲突")
    else:
        ev["bar"] = dict(packet, source_time=total["source_time"], received_time=total["received_time"],
                         payload=dict(common, **prices, upstream=HOST, evidence_ref=origin,
                         price_basis="unadjusted", volume_unit="share", currency="CNY",
                         known_at=total["received_time"]))
    return dict(packet, payload=dict(common, trade_status="traded", close_cny_unadjusted=prices["close"],
                                     reference_close_cny=tick["reference_close_cny"]))


def collect_dump(reader, kind, *, decoder=ths_dumps.DEFAULT_DECODER, preview=False):
    """Use the pinned reader unless a test supplies a decoder."""
    return ths_dumps.collect(reader, kind, decoder=decoder, authorize=_authorized, preview=preview)


def _dump_bars(reader, entities, *, replay=False):
    key = "ths-dump-" + _fingerprint(entities)
    _check(not replay or key in reader.state["receipts"], "缺少收盘导出原件")

    def load():
        grant = reader.plan["financial_api"]["market_dumps"]
        if grant.get("auto_increment") and needs_increment(reader):
            def fetch():
                result = collect_dump(reader, "daily-k-10d")
                return "ths-increment", result, reader.checked_time(), _canonical(result).encode()

            # Cache even a valid file that is one close behind. Do not spend
            # additional tickets on the same day or use a stale closing bar.
            receipt = reader.once("ths-increment", lambda item, at: item, load=fetch)
            _check(receipt["kind"] == "daily-k-10d" and receipt["last"] == reader.day,
                   "已收增量不含当日，不重复签出")
        at = reader.checked_time()
        rows = read_day(reader, reader.day, at)
        _check(set(entities) <= rows.keys(), "导出原件未覆盖本次证券或交易日")
        facts = {k: rows[k] for k in entities}
        return key, facts, at, _canonical(facts).encode()

    def verify(facts, at):
        _check(facts.keys() == set(entities) and all(
            key == row["entity_id"] and reader.day == row["trade_date"]
            and row["volume_shares"] > 0 and row["amount_cny"] > 0 for key, row in facts.items()),
            "导出日线身份或量额缺失")
        return facts

    return reader.once(key, verify, load=load)


def _daily_bars(reader, entities, *, replay=False):
    bars = {}
    for i in range(0, len(entities), 10):
        # Each accepted partial response narrows the next request in this group.
        pending = entities[i:i+10]
        while pending:
            bars.update(_closing_part(reader, "daily", pending, replay=replay))
            pending = [key for key in pending if key not in bars]
    return bars


def _collect_parts(reader, entities, use_dump):
    # Serial requests form a prefix of the frozen, sorted roster. The journal
    # keys only locate outstanding work. Never use them as evidence of prices.
    def first_missing(kind, size):
        groups = range(0, len(entities), size)
        def absent(i):
            return _part_key(kind, entities[i:i+size]) not in reader.state["receipts"]
        return size * bisect_left(groups, True, key=absent)

    def timed_bar(entity):
        # Only a pre-15:30 snapshot needs this extra local read. A date-only
        # dump cannot prove the final time for an auction/after-hours split.
        if use_dump:
            return False
        start = bisect_left(entities, entity) // 10 * 10
        return _daily_bars(reader, entities[start:start+10], replay=True)[entity]["source_time"]

    offset = first_missing("snapshot", 1)
    if offset == 0:
        if use_dump:
            _dump_bars(reader, entities)
        else:
            # The most recent batch may still have outstanding single-stock gaps.
            start = max(0, first_missing("daily", 10) - 10)
            _daily_bars(reader, entities[start:])
    for key in entities[offset:]:
        _closing_part(reader, "snapshot", [key], timed_bar=timed_bar)


def _reconcile(reader, proofs, snapshot):
    news, market = [], []
    for module, kind, result in proofs:
        if module is ths_market:
            market.append((kind, result))
        elif module is ths_news:
            news.append((kind, result))
        else:
            module.reconcile(kind, result, snapshot)
    excluded = frozenset()
    if market or any(kind == "notice-list" for kind, _ in news):
        _check("context" in reader.state["receipts"], "补证缺同批已核名册")
        master = reader.once("context", lambda data, at: data["master"])
        traded = traded_scope(master)
        _check(traded.keys() == {r["entity_id"] for r in snapshot["evidence"]}, "收盘补证与名册成交范围不符")
        excluded = master["securities"].keys() - traded.keys()
        if market:
            ths_market.reconcile_batch(market, snapshot, master["securities"], HOST)
    if news:
        for kind, result in news:
            ths_news.reconcile(kind, result, snapshot, excluded=excluded)
        ths_news.reconcile_batch([r for _, r in news], snapshot, HOST, excluded=excluded)


def check_cached_quote(reader, traded, snapshot):
    """Recheck pre-upgrade first receipts, never fetch or spend a second slot."""
    if not native_route(reader.plan, "daily"):
        return
    entities = sorted(traded)
    if not reader.plan["financial_api"].get("market_dumps", {}).get("use_daily"):
        _daily_bars(reader, entities, replay=True)
    for entity in entities:
        _closing_part(reader, "snapshot", [entity], replay=True)
    queries = _queries(reader.plan["financial_api"], reader.checked_time())
    _check(queries.keys() <= reader.state["receipts"].keys(), "缺少已登记的收盘补证")
    _reconcile(reader, (_supplement(reader, key, kind, query) for key, (kind, query) in queries.items()), snapshot)


def daily_quote(reader, securities):
    """Use one approved data leg, without ever using it as its own benchmark."""
    from .closing_rows import closing_leg, daily_inputs, raw_daily_snapshot

    opts = reader.plan["financial_api"]
    queries = _queries(opts, reader.checked_time())
    entities = sorted(securities)
    def fallback():
        return closing_leg(reader, "daily_fallback", securities, None)

    if (reader.state.get("pinned_legs", {}).get("daily") == "daily_fallback" or
            any(k.startswith("daily_fallback-part-") for k in reader.state["receipts"])):
        return fallback()
    use_dump = opts.get("market_dumps", {}).get("use_daily")
    try:
        _collect_parts(reader, entities, use_dump)
    except RequestPending:
        raise
    except (ConnectionError, TimeoutError):
        if ("daily_fallback" in reader.plan["routes"]
                and not any(k.startswith("ths-") for k in reader.state["receipts"])):
            return fallback()
        raise

    proofs = [_supplement(reader, key, kind, query) for key, (kind, query) in queries.items()]
    # Reopen every first receipt and verify its bytes, time and semantics
    # before any row is used, including receipts skipped during quota waits.
    bars = (_dump_bars if use_dump else _daily_bars)(reader, entities, replay=True)
    ticks = {}
    for key in entities:
        ticks.update(_closing_part(reader, "snapshot", [key], replay=True))

    def inputs(data, at):
        _check(data.keys() - {"trading_scope"} == {"snapshot"}, "补充依据字段异常")
        snapshot = raw_daily_snapshot(reader, data["snapshot"], at, ticks)
        scope = _scope(reader, data, entities)
        receipts = {k: v for k, v in reader.state["receipts"].items() if k.startswith(("ths-", "proof-"))}
        origin = _fingerprint([receipts, scope])
        snapshot["observations"] = [_stock(reader, ev, bars[ev["entity_id"]], ticks[ev["entity_id"]], origin, scope)
                                    for ev in snapshot["evidence"]]
        _reconcile(reader, proofs, snapshot)
        return dict(snapshot=snapshot, quote_origin=dict(upstream=HOST, evidence_ref=origin)), at
    quote, received = daily_inputs(reader, entities, inputs)
    return "daily", quote, received, _canonical(quote).encode()
