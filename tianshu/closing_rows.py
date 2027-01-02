"""Licensed closing replies on the existing Reader, scheduler and v0 contracts."""

import re
from datetime import time
from decimal import Decimal
from fractions import Fraction
from hashlib import sha256

from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import (CHINA, SSE_COLUMNS, _exchange_close, _in_units, _price, _reported_number,
                                _source_id, daily_measures, feed_host, normalized_id)
from .auto_close import EvidenceConflict
from .collection_state import TQ_MORE, RequestPending, TQMethodUnavailable, decode, private_read
from .market import check_exact_amount
from .facts import _canonical, _check, _fingerprint, _text, _utc, traded_scope
from .pipeline import _evidence_sources, _proof


def _exchange(data, route, batch, day, stocks, received):
    source = route["source"]
    result = {}
    for raw in data if isinstance(data, list) else [data]:
        code = "SH:stock:" + raw["code"] if source == "SSE" else "SZ:stock:" + raw["data"]["code"]
        _check(code in stocks, "原表含未请求或异市同码的证券")
        original = dict(source=source, entity_id=code, quality="available", batch_id=batch,
                        received_time=_utc(received), raw_close=raw)
        if source == "SSE":
            original["select"] = SSE_COLUMNS
        obs, native = _exchange_close(original)
        validate_observation(obs)
        _check(obs["payload"]["trade_date"] == day and native["name"] == stocks[code]["name"],
               "收盘原表与当日名册或交易日不一致")
        if code in result and _fingerprint(result[code][0]) != _fingerprint(original):
            raise EvidenceConflict("同股收盘原表冲突")
        result[code] = original, obs
    return result


_DATED = {"baostock-day", "tdx-tq-day", "akshare-day-em"}


def check_tq_page(result):
    values, counts = result["Value"], result["KlineTotal"]
    _check(result["ErrorId"] == "0" and result["has_more"] is False and result["KlinePaged"] is True
           and type(result["stock_total"]) is int and result["stock_total"] == len(values)
           and counts.keys() == values.keys(), "通达信日线不完整或分页不明")
    for field, expected in (("stock_page_index", 0), ("stock_page_count", len(values)),
                            ("next_stock_page_index", len(values))):
        if field in result:
            _check(type(result[field]) is int and result[field] == expected, "通达信原件页码冲突")
    if "stock_page_size" in result:
        _check(type(result["stock_page_size"]) is int and result["stock_page_size"] >= len(values) > 0,
               "通达信原件分页容量冲突")


def _dated_rows(data, wire, day, pending, *, request_id=None):
    """Parse one unadjusted day. No date label is an issuer timestamp."""
    if wire == "baostock-day":
        from .baostock import daily_rows
        return daily_rows(data, day, pending)
    raw = decode(data)
    table = {}
    if wire == "tdx-tq-day":
        if request_id is not None:
            from .quote_rows import _tq_result
            _tq_result(raw, request_id, {"format": wire})
        result = raw["result"]
        values = result["Value"]
        counts = result["KlineTotal"]
        check_tq_page(result)
        labels = {e[-6:]+"."+e[:2]: e for e in pending}
        columns = {"Date", "Time", "Open", "High", "Low", "Close", "Volume", "Amount", "ForwardFactor"}
        for code, entry in values.items():
            _check(code in labels and type(counts[code]) is int and counts[code] == 1
                   and entry["ErrorId"] == "0" and entry.keys() - {"ErrorId", "VolInStock"} == columns
                   and all(isinstance(v, list) and len(v) == 1 for k, v in entry.items() if k != "ErrorId")
                   and entry["Date"] == [day.replace("-", "")] and entry["Time"] == ["0"]
                   and ("VolInStock" not in entry or _reported_number(entry["VolInStock"][0]) == 0)
                   and _price(_reported_number(entry["ForwardFactor"][0])),
                   "通达信日线日期、证券、复权或列结构不符")
            table[labels[code]] = {k: entry[k][0] for k in columns}
    else:
        _check(wire == "akshare-day-em" and isinstance(raw, list), "日线格式不符")
        labels = {e[-6:]: e for e in pending}
        keys = {"日期", "股票代码", "开盘", "收盘", "最高", "最低", "成交量", "成交额", "振幅", "涨跌幅", "涨跌额", "换手率"}
        _check(len(labels) == len(pending), "日线证券市场不唯一")
        for entry in raw:
            _check(entry.keys() == keys and entry["日期"] == day and entry["股票代码"] in labels,
                   "日线原报字段、代码或日期不符")
            entity = labels[entry["股票代码"]]
            if entity in table and _fingerprint(table[entity]) != _fingerprint(entry):
                raise EvidenceConflict("同股同日原报有不同结果")
            table[entity] = entry

    result = {}
    for key, item in table.items():
        tq = wire == "tdx-tq-day"
        fields = ("Open", "High", "Low", "Close", "Volume", "Amount") if tq else (
                  "开盘", "最高", "最低", "收盘", "成交量", "成交额")
        opening, high, low, close, volume, amount = (_price(_reported_number(item[f])) for f in fields)
        for price in (opening, high, low, close):
            _in_units(price, 100)
        _check(low <= min(opening, close) <= max(opening, close) <= high, "日线高低价冲突")
        row = dict(entity_id=key, trade_date=day, open_cny=opening, high_cny=high, low_cny=low,
                   close_cny_unadjusted=close, is_st=None, turnover_pct=None)
        if tq:
            row.update(auction_shares=_in_units(volume, 1), auction_wan=amount)
        else:
            _in_units(amount, 1000)
            row.update(volume_lots=_in_units(volume, 1), amount_cny=amount,
                       delta=_reported_number(item["涨跌额"]), rate=_reported_number(item["涨跌幅"]),
                       amplitude=_reported_number(item["振幅"]))
            if item["换手率"] is not None:
                row["turnover_pct"] = _reported_number(item["换手率"])
                _check(row["turnover_pct"] >= 0, "日线换手率不能为负")
        result[key] = row
    return result


def _complete_day(route, ev, bar, proof):
    """Use disclosed totals and prior close. Never derive a share count from lots."""
    tq = route["format"] == "tdx-tq-day"
    required = {"version", "price_basis", "reference_close_cny", "volume_shares", "bar_scope"}
    if tq:
        required.update({"after_hours_shares", "auction_amount_basis"})
    _check(required <= proof.keys() and proof["version"] == route["version"]
           and proof["price_basis"] == "unadjusted" and proof["trading_scope"] == "full_day"
           and proof["bar_scope"] == ("auction" if tq else "full_day"), "日线版本、复权或统计范围未核准")
    prior = _price(proof["reference_close_cny"])
    _in_units(prior, 100)
    shares = proof["volume_shares"]
    _check(type(shares) is int and 0 < shares < 2**53, "缺少全日实际股数")
    close = bar["close_cny_unadjusted"]
    if tq:
        amount, _ = daily_measures(ev)
        parts = ev["amount_parts"]
        post = proof["after_hours_shares"]
        _check(amount and type(post) is int and 0 <= post < shares
               and post + bar["auction_shares"] == shares
               and Fraction(parts["after_hours_cny"]) == post * Fraction(close),
               "通达信日线与竞价、盘后量额不符")
        # Only a separately documented rounding convention may explain a
        # difference. Never manufacture exact yuan from a rounded display.
        original = parts["auction_cny"]
        if proof["auction_amount_basis"] == "half_up_0.01_wan":
            _check((_in_units(original, 1000) + 50_000) // 100_000 == _in_units(bar["auction_wan"], 100),
                   "竞价成交额与万元原报不符")
        else:
            _check(proof["auction_amount_basis"] == "exact_wan"
                   and Fraction(original) == Fraction(bar["auction_wan"]) * 10_000, "竞价金额精度未核准")
        bar["amount_cny"] = amount
        volume = bar["auction_shares"]
    else:
        original = bar["amount_cny"]
        volume = shares
        move = Fraction(close) - Fraction(prior)
        spread = Fraction(bar["high_cny"]) - Fraction(bar["low_cny"])
        _check(abs(100 * bar["volume_lots"] - shares) <= 99 and move == bar["delta"]
               and abs(100 * move / Fraction(prior) - Fraction(bar["rate"])) <= Fraction(1, 200)
               and abs(100 * spread / Fraction(prior) - Fraction(bar["amplitude"])) <= Fraction(1, 200),
               "东财日线手数、涨幅、振幅或适用前收不符")
    check_exact_amount((bar["open_cny"], bar["high_cny"], bar["low_cny"], close), volume, original)
    bar.update(volume_shares=shares, reference_close_cny=prior)
    return required


def _bind(route, ev, bar, publication, at):
    """A date-only bar needs separate issuer evidence, bound to its exact bytes."""
    validate_observation(publication)
    key = ev["entity_id"]
    proof = publication["payload"]
    scope = {k: ev[k] for k in ("entity_id", "batch_id", "trade_date")}
    extra = _complete_day(route, ev, bar, proof) if route["format"] != "baostock-day" else set()
    _check(publication["source"] == route["source"] and publication["quality"] == "available"
           and publication["entity_id"] == key == bar["entity_id"]
           and proof.keys() - {"trading_scope"} - extra == scope.keys() | {"upstream", "raw_sha256", "evidence_ref"}
           and all(proof[k] == v for k, v in scope.items())
           and proof["upstream"] == route["upstream"] and proof["raw_sha256"] == bar["raw_sha256"]
           and _text(proof["evidence_ref"]), "日线发布时间与原件、上游或身份不符")
    stamp = parse_timestamp(publication["source_time"])
    if bar["trade_date"] >= "2026-07-06" or "trading_scope" in proof:
        _check(proof.get("trading_scope") == "full_day" and stamp.astimezone(CHINA).time() >= time(15, 30),
               "待核盘后全日量额统计口径及最终源时刻")
    received = parse_timestamp(bar["received_time"])
    known = max(received, parse_timestamp(publication["received_time"]))
    _check(stamp.astimezone(CHINA).date().isoformat() == bar["trade_date"] and stamp <= received
           and known <= parse_timestamp(ev["known_at"]) <= at, "日线发布时间、收件或可知时刻冲突")
    _check(bar["is_st"] is None or bar["is_st"] is ev["is_st"], "日线警示状态冲突")
    _check(ev.get("amount_unit", "CNY") == "CNY" and ev.get("amount", bar["amount_cny"]) == bar["amount_cny"],
           "日线金额或单位冲突")
    ev.update(amount_unit="CNY", amount=bar["amount_cny"])
    original = dict(schema_version=0, quality="available", entity_id=key, source=route["source"],
                    source_time=publication["source_time"], received_time=bar["received_time"])
    info = dict(scope, upstream=route["upstream"], known_at=_utc(known), evidence_ref=bar["raw_sha256"])
    ohlc = dict(open=bar["open_cny"], high=bar["high_cny"], low=bar["low_cny"],
                close=bar["close_cny_unadjusted"], volume=bar["volume_shares"])
    if "bar" in ev:
        _check(all(ev["bar"]["payload"][k] == v for k, v in ohlc.items()), "日线与已收量价冲突")
    else:
        ev["bar"] = dict(original, payload=dict(info, **ohlc, currency="CNY",
                                                volume_unit="share", price_basis="unadjusted"))
    turn = bar["turnover_pct"]
    if turn is not None:
        measures = ev.setdefault("measurements", {})
        if "turnover_pct" in measures:
            _check(measures["turnover_pct"]["payload"]["turnover_pct"] == turn, "日线与已收换手率冲突")
        elif turn > 0:
            measures["turnover_pct"] = dict(original, payload=dict(info, turnover_pct=turn))
        else:
            _check(ev.get("turnover_pct") in (None, 0) and ev.get("turnover_bp") in (None, 0),
                   "零换手率与原件冲突")
    return dict(original, payload=dict(scope, trade_status="traded", close_cny_unadjusted=ohlc["close"],
                                       reference_close_cny=bar["reference_close_cny"]))


def offline_day(inputs, reference, permit, original):
    """Bind a single private receipt to an independently scoped run, without a Reader or requests."""
    from .quote_rows import _CLOSE, _tq_request

    try:
        supplemental = private_read(inputs)
        bundle = decode(supplemental)
        ref = decode(private_read(reference))
        rights = decode(private_read(permit))
        _check(bundle.keys() == {"snapshot", "publications", "receipt"},
               "离线日线须提供快照、逐股发布证据和原始收件记录")
        data, pubs, receipt = (bundle[k] for k in ("snapshot", "publications", "receipt"))
        day, master = rights["trade_date"], rights["master"]
        traded = traded_scope(master)
        origin = ref["quote_origin"]
        source, upstream = ref["source"], origin["upstream"]
        wire = receipt["format"]
        _check(wire in ("tdx-tq-day", "baostock-day"), "离线原件仅支持通达信单页日线或 BaoStock 日线 CSV")
        provider = _CLOSE[wire]
        _check(_source_id(upstream) == provider and feed_host(source) in (None, provider)
               and origin.keys() == {"upstream", "evidence_ref"}
               and _source_id(master["source"]) not in {provider, _source_id(source)},
               "日线原件格式、来源、上游不符或缺独立名册")
        _check("observations" not in data and data["mode"] == rights["mode"] in ("daily", "historical")
               and rights["local_analysis_and_archive"] is True and {source, upstream} <= set(rights["sources"])
               and rights["batch_id"] == ref["batch_id"] and master["trade_date"] == day
               and traded.keys() == ref["closes"].keys() == pubs.keys()
               and len(data["evidence"]) == len(traded)
               and {ev["entity_id"] for ev in data["evidence"]} == traded.keys(),
               "原件须有匹配用途、授权及同批逐股证据与独立核价，不能按回包缩小范围")
        at = parse_timestamp(data.get("decision_at", ref["as_of"]))
        received = parse_timestamp(receipt["received_time"])
        _check(received <= at and parse_timestamp(master["known_at"]) <= at,
               "原件收件或独立名册晚于原判定时刻")
        route = dict(format=wire, source=source, upstream=upstream)
        requested, request_id = list(traded), None
        if wire == "tdx-tq-day":
            _check(receipt.keys() == {"format", "received_time", "version", "request"},
                   "缺少通达信原请求、收件时刻或实际模块版本")
            req = receipt["request"]
            request_id = req["id"]
            _check(type(request_id) is int and isinstance(receipt["version"], str)
                   and re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", receipt["version"]),
                   "须提供通达信原请求、收件时刻及实际模块版本")
            route["version"] = receipt["version"]
            requested = [s[-2:] + ":stock:" + s[:6] for s in req["params"]["stock_list"]]
            expected = _tq_request(wire, requested, request_id, day)
            if "jsonrpc" in req:
                expected["jsonrpc"] = "2.0"
            _check(_canonical(req) == _canonical(expected)
                   and (set(requested) & master["securities"].keys()) == traded.keys(),
                   "通达信原请求与名册、交易日或未复权单日口径不符")
        else:
            _check(receipt.keys() == {"format", "received_time"}, "日线 CSV 收件记录字段不符")

        # Verify the whole requested page before projecting a smaller independent roster.
        raw = private_read(original)
        rows = _dated_rows(raw, wire, day, requested, request_id=request_id)
        _check(rows.keys() == set(requested), "原件未完整覆盖原请求，禁止摘取部分结果")
        digest = sha256(raw).hexdigest()
        refs = {digest, sha256(supplemental).hexdigest(), normalized_id(origin["evidence_ref"])}
        refs.update(normalized_id(p["payload"]["evidence_ref"]) for p in pubs.values())
        benchmark = ref["benchmark"]
        _check(all(normalized_id(p["evidence_ref"]) not in refs
                   for p in (benchmark, *benchmark.get("origins", {}).values())),
               "独立核价不能复用原件或逐股发布证据")
        data["observations"] = []
        for ev in data["evidence"]:
            key = ev["entity_id"]
            if wire == "tdx-tq-day":
                _check("amount_parts" in ev, "通达信竞价量额不能作全日量额，缺少竞价及盘后成交额分项")
            bar = rows[key] | dict(received_time=_utc(received), raw_sha256=digest)
            data["observations"].append(_bind(route, ev, bar, pubs[key], at))
        # Pin the local proof as well as the raw bytes, as in the scheduler.
        origin["evidence_ref"] = _fingerprint([origin["evidence_ref"], digest, receipt, pubs])
        return data, ref, rights
    except (KeyError, TypeError, IndexError, ArithmeticError, AttributeError, RecursionError) as exc:
        raise ValueError("离线日线原件、收件记录、逐股发布或全日量额依据不完整") from exc


def _covers(route, entity):
    if route["format"] in _DATED:
        return entity.startswith(("SH:stock:60", "SH:stock:688", "SZ:stock:00", "SZ:stock:30"))
    return entity.startswith({"sse-close": "SH:stock:60", "szse-close": "SZ:stock:00"}[route["format"]])


def _parts(reader, name, traded, alternate):
    routes = reader.plan["routes"]
    batch, day = reader.plan["batch_id"], reader.day
    records, receipts, suppliers = {}, {}, {}
    pins = reader.state.get("pinned_legs", {})
    outside = [k for k in sorted(traded) if not _covers(routes[name], k)]
    _check(not outside or alternate and all(_covers(routes[alternate], k) for k in outside),
           "收盘原表未获准覆盖该市场或证券范围")

    def collect(leg, keys, parent=None):
        route = routes[leg]
        size = route["batch_size"]
        binary = route["format"] in _DATED
        for start in range(0, len(keys), size):
            pending = keys[start:start+size]
            while pending:
                key = leg + "-part-" + _fingerprint(pending)
                slot = (parent or key) if alternate else None
                if leg == name and alternate and pins.get(key) == alternate:
                    collect(alternate, pending, key)
                    break

                def load():
                    query = {"entity_id": pending}
                    if route["format"] == "sse-close":
                        query["select"] = SSE_COLUMNS
                    elif route["format"] == "akshare-day-em":
                        query.update(period="daily", adjust="", start_date=day.replace("-", ""),
                                     end_date=day.replace("-", ""))
                    _, value, at, raw = reader._read_route(leg, "daily", query, switch=False, slot=slot)
                    return key, value, at, raw

                def check(data, at):
                    if binary:
                        rows = _dated_rows(data, route["format"], day, pending)
                        digest = sha256(data).hexdigest()
                        for row in rows.values():
                            row.update(received_time=_utc(at), raw_sha256=digest)
                    else:
                        rows = _exchange(data, route, batch, day, {k: traded[k] for k in pending}, at)
                    _check(rows, "没有可核对的收盘行，按本路额度退避")
                    return rows

                try:
                    rows = reader.once(key, check, load=load, binary=binary)
                except (ConnectionError, TimeoutError) as exc:
                    if isinstance(exc, RequestPending) and not exc.limited:
                        raise
                    if (leg != name or not alternate or key in reader.state.get("pinned_legs", {})
                            or not all(_covers(routes[alternate], k) for k in pending)):
                        raise
                    # The fallback's first delivered response binds this missing
                    # group. Never spend its quota on a prior successful group.
                    collect(alternate, pending, key)
                    break
                receipts[key] = reader.state["receipts"][key]
                for entity, row in rows.items():
                    _check(entity not in records, "收盘原件重复覆盖同一证券")
                    records[entity] = row
                    suppliers[entity] = (leg, receipts[key]["digest"])
                pending = [k for k in pending if k not in records]

    # Disjoint venues have their own quotas. A wait at one venue must
    # not prevent the other venue's first receipt from being preserved.
    waiting = []
    failures = []
    for leg, group in ((name, sorted(traded.keys() - set(outside))), (alternate, outside)):
        if group:
            try:
                collect(leg, group)
            except RequestPending as exc:
                waiting.append(exc)
            except (ConnectionError, TimeoutError) as exc:
                failures.append(exc)
    if failures:
        raise failures[0]
    if waiting:
        raise min(waiting, key=lambda exc: exc.due)
    _check(records.keys() == traded.keys(), "收盘原件未覆盖本批名册")
    legs = {leg for leg, _ in suppliers.values()}
    lead = name if name in legs else alternate
    origin = dict(upstream=routes[lead]["upstream"], evidence_ref=_fingerprint(receipts))
    if len(legs) > 1:
        origin["origins"] = {k: dict(source=routes[leg]["source"], upstream=routes[leg]["upstream"],
                                      evidence_ref=digest) for k, (leg, digest) in suppliers.items()}
    dated = {k: routes[leg] for k, (leg, _) in suppliers.items() if routes[leg]["format"] in _DATED}
    return lead, records, origin, dated


def _benchmark(reader, name, records, origin, close):
    route = reader.plan["routes"][name]
    rows = {key: obs for key, (_, obs) in records.items()}
    clocks = {key: {k: obs[k] for k in ("source_time", "received_time")} for key, obs in rows.items()}
    # Summary uses the oldest source time. Each stock retains its own two clocks.
    stamp = min(parse_timestamp(r["source_time"]) for r in rows.values())
    at = max(parse_timestamp(r["received_time"]) for r in rows.values())
    proof = dict(origin, source=route["source"], trade_date=reader.day,
                 source_time=stamp.isoformat(), received_time=_utc(at), known_at=_utc(at), clocks=clocks,
                 batch_id="reference-" + origin["evidence_ref"],
                 exchange_rows={key: original for key, (original, _) in records.items()})
    return dict(benchmark=proof, session_close=close, as_of=_utc(at),
                closes={k: v["payload"]["close_cny_unadjusted"] for k, v in rows.items()},
                reference_closes={k: v["payload"]["reference_close_cny"] for k, v in rows.items()}), at


def raw_daily_snapshot(reader, snapshot, at, quotes):
    """Bind raw supplemental evidence before its first receipt becomes immutable."""
    # Reopen the exact local roster already accepted by the scheduler. Never
    # request an updated roster mid-batch or modify the raw response on disk.
    _check("context" in reader.state["receipts"], "缺少本批已核日历名册")
    context = reader.once("context", lambda data, received: data)
    calendar, master = context["calendar"], context["master"]
    stocks = traded_scope(master)
    market, rows = snapshot["market"], snapshot["evidence"]
    day, batch = reader.day, reader.plan["batch_id"]
    _check("observations" not in snapshot and snapshot["mode"] == "daily"
           and at < parse_timestamp(snapshot["expires_at"])
           and snapshot["calendar_source"] == calendar["source"] and snapshot["master_source"] == master["source"]
           and calendar["trade_date"] == master["trade_date"] == day
           and market["source"] == reader.plan["routes"]["daily_inputs"]["source"]
           and parse_timestamp(calendar["session_close"]) <= _proof(market, day, batch, at)
           and len(rows) == len(quotes) and {r["entity_id"] for r in rows} == quotes.keys() == stocks.keys(),
           "日线补充证据与收盘批次、时点或名册不符")
    _check(_evidence_sources(snapshot) <= set(reader.plan["sources"]),
           "日线证据来源或上游未获本批留档授权")
    for row in rows:
        key = row["entity_id"]
        stock = stocks[key]
        known = _proof(row, day, batch, at)
        _check(row["source"] in reader.plan["sources"] and parse_timestamp(quotes[key]["received_time"]) <= known,
               "个股证据尚未齐备或来源未获准")
        missing = []
        for field in ("name", "sector", "is_st", "tradable"):
            if field not in row:
                missing.append(field)
                continue
            value = row[field]
            _check(type(value) is bool if field in ("is_st", "tradable") else _text(value), "证券身份或状态未知")
            if value != stock[field]:
                raise EvidenceConflict("同批个股证据与已核名册冲突")
        if missing:
            _check(row["source"] == master["source"] and parse_timestamp(master["known_at"]) <= known,
                   "缺同源同股的当日名册依据")
            row.update({field: stock[field] for field in missing})
    return snapshot


def _tq_fields(reader, entities, route):
    """Optional same-machine rows share the TDX budget and daily receipt digest."""
    receipts = reader.state["receipts"]
    size = route["batch_size"]
    stocks = sorted(k for k in entities if k.startswith(("SH:stock:", "SZ:stock:")))
    extra = {}
    for i in range(0, len(stocks), size):
        group = stocks[i:i + size]
        key = "daily-part-tq-" + _fingerprint(group)
        if key not in receipts and ("daily_inputs" in receipts or reader.state.get("tq_more_unavailable")):
            continue  # Keep accepted groups, never retry a missing method in this day's batch.

        def load():
            _, raw, at, _ = reader._read_route("tq_more", "daily", {"entity_id": group}, switch=False)
            return key, raw, at, raw

        def check(raw, at):
            result = decode(raw)["result"]
            data = result.get("Value", result)
            codes = {e[-6:] + "." + e[:2]: e for e in group}
            _check(isinstance(data, dict) and data.keys() <= codes.keys(), "通达信扩展字段含批外证券")
            for code, item in data.items():
                _check(isinstance(item, dict) and item.keys() - {"HqDate", "ErrorId"} <= set(route["fields"])
                       and item.get("ErrorId", "0") == "0" and item["HqDate"] == reader.day.replace("-", ""),
                       "通达信扩展字段、行情日期或数据状态不符")
                extra[codes[code]] = (item, at, _fingerprint({code: item}))

        try:
            reader.once(key, check, load=load, binary=True)
        except TQMethodUnavailable:
            reader.state["tq_more_unavailable"] = True
            reader.save()
            break
        except RequestPending as delay:
            if (not delay.limited and delay.due < parse_timestamp(reader.plan["valid_until"])
                    and delay.due.astimezone(CHINA).date().isoformat() == reader.day):
                raise
            break
        except (ConnectionError, TimeoutError):
            # No substitute value and no switch of a successfully received price leg.
            break
    return extra


def _bind_tq_fields(route, ev, publication, receipt):
    """Only a matching final publication may promote a dated, possibly rounded display."""
    item, received, digest = receipt
    validate_observation(publication)
    proof = publication["payload"]
    scope = {k: ev[k] for k in ("entity_id", "batch_id", "trade_date")}
    units = proof["units"]
    _check(publication["quality"] == "available" and publication["source"] == route["source"]
           and publication["entity_id"] == ev["entity_id"] and all(proof[k] == v for k, v in scope.items())
           and proof.keys() == scope.keys() | {"upstream", "version", "row_sha256", "evidence_ref", "units",
                                                "trading_scope", "value_basis"}
           and proof["upstream"] == route["upstream"] and proof["version"] == route["version"]
           and _text(proof["evidence_ref"]) and proof["row_sha256"] == digest
           and proof["value_basis"] == "exact" and proof["trading_scope"] == "full_day"
           and isinstance(units, dict) and units and units.keys() <= set(route["fields"]),
           "通达信扩展字段缺同股、同版、全日精确值的原件依据")
    stamp = parse_timestamp(publication["source_time"]).astimezone(CHINA)
    known = max(received, parse_timestamp(publication["received_time"]))
    _check(stamp.date().isoformat() == ev["trade_date"] and stamp.time() >= time(15, 30)
           and stamp <= received and known <= parse_timestamp(ev["known_at"]),
           "通达信扩展字段的发布、收件或判定可知时点冲突")
    packet = dict(publication, received_time=_utc(received))
    basis = dict(scope, upstream=route["upstream"], known_at=_utc(known), evidence_ref=_fingerprint(publication))
    readings = ev.setdefault("measurements", {})
    for field, unit in units.items():
        name, expected, scale = TQ_MORE[field]
        _check(unit == expected and isinstance(item.get(field), str), "通达信扩展字段缺少原值或单位不符")
        raw = _reported_number(item[field])
        if field == "fHSL":
            _check(raw > 0, "通达信补充换手须为已证正值")
            value = raw
            payload = dict(basis, turnover_pct=value)
        else:
            cents = _in_units(raw.copy_abs(), scale * 100)
            value = Decimal(f"{-cents if raw < 0 else cents}e-2")
            payload = dict(basis, trading_scope=proof["trading_scope"], value_basis=proof["value_basis"])
            payload[name] = value
        # Keep each issuer and clock separate, even when another source
        # supplied other pattern inputs for the same security.
        reading = readings.setdefault(name, dict(packet, payload=payload))
        _check(reading["payload"][name] == value, "同股补充行情与通达信原件冲突")


def daily_inputs(reader, entities, verify):
    """Attach verified optional TQ fields before freezing the first supplemental reply."""
    route = reader.plan["routes"].get("tq_more")
    if not route:
        return reader.once("daily_inputs", verify)
    extra = _tq_fields(reader, entities, route)

    def inputs(data, at):
        proofs = data.pop("tq_more", {})
        _check(isinstance(proofs, dict) and proofs.keys() <= set(entities), "通达信发布原件超出已核名册")
        result, known = verify(data, at)
        for ev in result["snapshot"]["evidence"]:
            entity = ev["entity_id"]
            if entity in extra and entity in proofs:
                _bind_tq_fields(route, ev, proofs[entity], extra[entity])
        return result, known

    return reader.once("daily_inputs", inputs)


def _daily(reader, records, origin, dated):

    def inputs(data, at):
        _check(data.keys() == ({"snapshot", "publications"} if dated else {"snapshot"}), "日线补充字段异常")
        quotes = {k: row if k in dated else row[1] for k, row in records.items()}
        snapshot = raw_daily_snapshot(reader, data["snapshot"], at, quotes)
        if dated:
            pubs = data["publications"]
            _check(isinstance(pubs, dict) and pubs.keys() == dated.keys(), "缺逐股日线发布时间原件")
        snapshot["observations"] = []
        for entry in snapshot["evidence"]:
            entity = entry["entity_id"]
            row = records[entity]
            obs = _bind(dated[entity], entry, row, pubs[entity], at) if entity in dated else row[0]
            snapshot["observations"].append(obs)
        digest = _fingerprint([origin["evidence_ref"], data.get("publications")])
        return dict(snapshot=snapshot, quote_origin=dict(origin, evidence_ref=digest)), at

    return daily_inputs(reader, records, inputs)


def check_distinct_receipts(reader, reference):
    """Grouping originals must not hide a shared receipt or issuer publication."""
    receipts = reader.state["receipts"]

    def originals(leg, origin):
        refs = {normalized_id(item["evidence_ref"])
                for item in (origin, *origin.get("origins", {}).values())}
        groups = (leg + "-part-", leg + "_fallback-part-")
        if leg == "daily":
            groups += ("ths-", "daily_inputs")
        refs.update(row["digest"] for key, row in receipts.items()
                    if key == leg or key.startswith(groups))
        return refs

    prices = originals("daily", reference["quote_origin"])
    checks = originals("reference", reference["benchmark"])
    if "daily_inputs" in receipts:
        # Read only the already pinned, digest-checked file. No provider request.
        def publications(data, _at):
            refs = {normalized_id(item["payload"]["evidence_ref"])
                    for group in ("publications", "tq_more") for item in data.get(group, {}).values()}
            refs.update(normalized_id(item["payload"]["row_sha256"]) for item in data.get("tq_more", {}).values())
            if data.get("trading_scope"):
                refs.add(normalized_id(data["trading_scope"]["evidence_ref"]))
            return refs

        prices.update(reader.once("daily_inputs", publications))
    if prices & checks:
        raise EvidenceConflict("行情与独立核价共用日线原件或发布证据")


def closing_leg(reader, name, traded, session_close):
    """A partial receipt pins its provider. A network failure cannot launder a conflict."""
    routes = reader.plan["routes"]

    def load(leg, alternate=None):
        if "format" not in routes[leg]:
            return reader._read_route(leg, "daily", {}, switch=False)
        leg, records, origin, dated = _parts(reader, leg, traded, alternate)
        if leg.startswith("reference"):
            result, at = _benchmark(reader, leg, records, origin, session_close)
        else:
            result, at = _daily(reader, records, origin, dated)
        return leg, result, at, _canonical(result).encode()

    def started(leg):
        return any(k.startswith(leg + "-part-") for k in reader.state["receipts"])

    backup = name + "_fallback"
    pinned = reader.state.get("pinned_legs", {}).get(name)
    if not pinned and "format" in routes[name] and "format" in routes.get(backup, {}):
        return load(name, backup)
    if backup in routes and (pinned == backup or started(backup)):
        return load(backup)
    try:
        return load(name)
    except (ConnectionError, TimeoutError) as exc:
        if isinstance(exc, RequestPending) and not exc.limited:
            raise
        if backup in routes and not pinned and not started(name):
            return load(backup)
        raise
