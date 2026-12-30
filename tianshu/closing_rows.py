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


def _parts(reader, name, traded):
    route = reader.plan["routes"][name]
    batch, day = reader.plan["batch_id"], reader.day
    binary = route["format"] == "baostock-day"
    records, receipts = {}, {}
    size = route["batch_size"]
    ordered = sorted(traded)
    for start in range(0, len(ordered), size):
        pending = ordered[start:start+size]
        while pending:
            key = name + "-part-" + _fingerprint(pending)

            def load():
                query = {"entity_id": pending}
                if route["format"] == "sse-close":
                    query["select"] = SSE_COLUMNS
                _, value, at, raw = reader._read_route(name, "daily", query, switch=False)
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

            records.update(reader.once(key, check, load=load, binary=binary))
            receipts[key] = reader.state["receipts"][key]
            pending = [k for k in pending if k not in records]
    return records, _fingerprint(receipts)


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
            raw = original["raw_close"]["data"]
            shown = (raw["volume"] + raw["volumeAhT"]) * 100
            _check(abs(fields["volume"] - shown) <= 99, "深市原表整手区间与日线股数冲突")


def _benchmark(reader, name, records, digest, close, snapshot):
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
    proof = dict(source=route["source"], upstream=route["upstream"], trade_date=reader.day,
                 source_time=stamp.isoformat(), received_time=_utc(at), known_at=_utc(at), clocks=clocks,
                 evidence_ref=digest, batch_id="reference-" + digest)
    return dict(benchmark=proof, session_close=close, as_of=_utc(at),
                closes={k: v["payload"]["close_cny_unadjusted"] for k, v in rows.items()},
                reference_closes={k: v["payload"]["reference_close_cny"] for k, v in rows.items()}), at


def _daily(reader, name, records, digest):
    route = reader.plan["routes"][name]
    csv = route["format"] == "baostock-day"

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
            _check(isinstance(pubs, dict) and pubs.keys() == records.keys(), "缺逐股日线发布时间原件")
            snapshot["observations"] = [bind(route, entry, records[entry["entity_id"]],
                pubs[entry["entity_id"]], at) for entry in snapshot["evidence"]]
        else:
            snapshot["observations"] = [item[0] for item in records.values()]
        origin = _fingerprint([digest, data.get("publications")])
        return dict(snapshot=snapshot, quote_origin=dict(upstream=route["upstream"], evidence_ref=origin)), at

    return reader.once("daily_inputs", inputs)


def closing_leg(reader, name, traded, session_close, snapshot=None):
    """A partial receipt pins its provider. A network failure cannot launder a conflict."""
    routes = reader.plan["routes"]

    def load(leg):
        if "format" not in routes[leg]:
            return reader._read_route(leg, "daily", {}, switch=False)
        records, digest = _parts(reader, leg, traded)
        if leg.startswith("reference"):
            result, at = _benchmark(reader, leg, records, digest, session_close, snapshot)
        else:
            result, at = _daily(reader, leg, records, digest)
        return leg, result, at, _canonical(result).encode()

    def started(leg):
        return any(k.startswith(leg + "-part-") for k in reader.state["receipts"])

    backup = name + "_fallback"
    pinned = reader.state.get("pinned_legs", {}).get(name)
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
