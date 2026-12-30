"""Licensed closing replies on the existing Reader, scheduler and v0 contracts."""

from decimal import Decimal
from fractions import Fraction
from hashlib import sha256

from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import SSE_COLUMNS, _exchange_close, daily_measures
from .auto_close import EvidenceConflict
from .collection_state import RequestPending
from .facts import _canonical, _check, _fingerprint, _utc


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


def _covers(route, entity):
    return entity.startswith({"sse-close": "SH:stock:60", "szse-close": "SZ:stock:00",
                              "baostock-day": ("SH:stock:60", "SH:stock:688", "SZ:stock:00", "SZ:stock:30")}
                             [route["format"]])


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
        binary = route["format"] == "baostock-day"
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
                    _, value, at, raw = reader._read_route(leg, "daily", query, switch=False, slot=slot)
                    return key, value, at, raw

                def check(data, at):
                    if binary:
                        from .baostock import daily_rows
                        rows = daily_rows(data, day, pending)
                        digest = sha256(data).hexdigest()
                        for row in rows.values():
                            row.update(received_time=_utc(at), raw_sha256=digest)
                    else:
                        rows = _exchange(data, route, batch, day, {k: traded[k] for k in pending}, at)
                    _check(rows, "没有可核对的收盘行，按本路额度退避")
                    return rows

                try:
                    rows = reader.once(key, check, load=load, binary=binary)
                except RequestPending:
                    raise
                except (ConnectionError, TimeoutError):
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
    csv = {k: routes[leg] for k, (leg, _) in suppliers.items() if routes[leg]["format"] == "baostock-day"}
    return lead, records, origin, csv


def _crosscheck(snapshot, records):
    """A matching close cannot erase conflicting comparable turnover or volume."""
    for ev in snapshot["evidence"]:
        original, _ = records[ev["entity_id"]]
        _, native = _exchange_close(original)
        total, reported_turn = daily_measures({"name": ev["name"]}, native)
        amount, turn = daily_measures(ev)
        if amount is not None:
            _check(ev.get("amount_unit") == "CNY" and type(amount) in (int, Decimal) and amount == total,
                   "独立原表与日线成交总额不一致")
        extra = ev.get("measurements", {}).get("turnover_pct")
        if extra:
            turn = extra["payload"]["turnover_pct"]
        if reported_turn is not None and turn is not None:
            _check(type(turn) in (int, Decimal) and abs(Fraction(turn)-Fraction(reported_turn)) <= Fraction(1, 200),
                   "原表披露换手率与日线不一致")
        if "bar" not in ev:
            continue
        fields = ev["bar"]["payload"]
        prices = native["bar"]
        _check(all(Decimal(prices[k]) == fields[k] for k in ("open", "high", "low", "close")),
               "独立原表与日线四价不一致")
        if prices["volume"] is not None:
            _check(int(prices["volume"]) == fields["volume"], "独立原表与日线成交股数不一致")
        else:
            # The only supported SZSE display uses whole lots, including the
            # separate after-hours column. This is a bound, never an exact count.
            after = Fraction(native["after_hours_cny"]) / Fraction(Decimal(prices["close"]))
            maximum = native["auction_volume_upper_shares"] + after
            _check(maximum - 198 <= fields["volume"] <= maximum, "深市原表整手区间与日线股数冲突")


def _benchmark(reader, name, records, origin, close, snapshot):
    try:
        _crosscheck(snapshot, records)
    except ValueError as exc:
        raise EvidenceConflict("已收独立原表与本批日线冲突") from exc
    route = reader.plan["routes"][name]
    rows = {key: obs for key, (_, obs) in records.items()}
    clocks = {key: {k: obs[k] for k in ("source_time", "received_time")} for key, obs in rows.items()}
    # Summary uses the oldest source time. Each stock retains its own two clocks.
    stamp = min(parse_timestamp(r["source_time"]) for r in rows.values())
    at = max(parse_timestamp(r["received_time"]) for r in rows.values())
    proof = dict(origin, source=route["source"], trade_date=reader.day,
                 source_time=stamp.isoformat(), received_time=_utc(at), known_at=_utc(at), clocks=clocks,
                 batch_id="reference-" + origin["evidence_ref"])
    return dict(benchmark=proof, session_close=close, as_of=_utc(at),
                closes={k: v["payload"]["close_cny_unadjusted"] for k, v in rows.items()},
                reference_closes={k: v["payload"]["reference_close_cny"] for k, v in rows.items()}), at


def _daily(reader, records, origin, csv):

    def inputs(data, at):
        snapshot = data["snapshot"]
        _check(data.keys() == ({"snapshot", "publications"} if csv else {"snapshot"})
               and "observations" not in snapshot
               and snapshot["market"]["source"] == reader.plan["routes"]["daily_inputs"]["source"]
               and len(snapshot["evidence"]) == len(records)
               and {r["entity_id"] for r in snapshot["evidence"]} == records.keys(),
               "日线补充证据来源或名册冲突")
        if csv:
            from .baostock import bind
            pubs = data["publications"]
            _check(isinstance(pubs, dict) and pubs.keys() == csv.keys(), "缺逐股日线发布时间原件")
        snapshot["observations"] = []
        for entry in snapshot["evidence"]:
            entity = entry["entity_id"]
            row = records[entity]
            obs = bind(csv[entity], entry, row, pubs[entity], at) if entity in csv else row[0]
            snapshot["observations"].append(obs)
        digest = _fingerprint([origin["evidence_ref"], data.get("publications")])
        return dict(snapshot=snapshot, quote_origin=dict(origin, evidence_ref=digest)), at

    return reader.once("daily_inputs", inputs)


def closing_leg(reader, name, traded, session_close, snapshot=None):
    """A partial receipt pins its provider. A network failure cannot launder a conflict."""
    routes = reader.plan["routes"]

    def load(leg, alternate=None):
        if "format" not in routes[leg]:
            return reader._read_route(leg, "daily", {}, switch=False)
        leg, records, origin, csv = _parts(reader, leg, traded, alternate)
        if leg.startswith("reference"):
            result, at = _benchmark(reader, leg, records, origin, session_close, snapshot)
        else:
            result, at = _daily(reader, records, origin, csv)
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
    except RequestPending:
        raise
    except (ConnectionError, TimeoutError):
        if backup in routes and not pinned and not started(name):
            return load(backup)
        raise
