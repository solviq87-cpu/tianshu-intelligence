"""Cross-check daily evidence and project only its public attribution and time fields."""
from decimal import Decimal
import json

from tools.verify_daily import _exchange_close, _price, normalized_id
from .facts import _fingerprint, snapshotter
from .journal import _checked_runs, _utc


def _source(name):
    # An old local file may have used a request URL instead of a provider name.
    if not isinstance(name, str) or not name:
        return "来源未记录"
    if not all(c.isalnum() or c in " ._-()（）·" for c in name):
        return "来源详见本机留档"
    return name


def project_evidence(run, *, subset=False, sectors=False):
    """Consume the private inputs of a disposable copy. Never re-score or contact a source."""
    if "frozen_inputs" not in run:
        return
    try:
        _project(run, subset, sectors)
    except (KeyError, TypeError, AttributeError, ArithmeticError, IndexError, RecursionError) as exc:
        raise ValueError("冻结行情证据缺失或结构损坏") from exc


def _project(run, subset, sectors):
    """Read only attribution and times from the same snapshot, never score it again."""
    frozen = run.pop("frozen_inputs")
    ref, data = json.loads(frozen, parse_float=Decimal)
    market = data["market"]
    snapshot = snapshotter(market)
    stocks = {s["entity_id"]: s for s in data["evidence"]}
    quotes = {q["entity_id"]: q for q in data["observations"]}
    entities = {r["entity_id"] for r in run["rows"]}
    if (len(quotes) != len(data["observations"]) or len(stocks) != len(data["evidence"])
            or quotes.keys() != stocks.keys() or quotes.keys() != ref["closes"].keys()
            or quotes.keys() != ref["reference_closes"].keys()
            or len(entities) != len(run["rows"]) or not entities <= quotes.keys()
            or not subset and entities != quotes.keys()):
        raise ValueError("留档证券集合与冻结证据不符")
    if (ref["batch_id"], ref["source"], data["mode"]) != (run["batch_id"], run["source"], run["mode"]):
        raise ValueError("日线核对基准与留档不符")
    if (market["trade_date"], market["batch_id"]) != (run["trade_date"], run["batch_id"]):
        raise ValueError("市场证据与留档批次不符")
    run["market_evidence"] = {"source": _source(market["source"]), "known_at": market["known_at"]}
    if "benchmark_source" in run:
        check = ref["benchmark"]
        if (check["source"], check["source_time"]) != (run["benchmark_source"], run["benchmark_time"]):
            raise ValueError("核价证据与留档记录不符")
        run["benchmark_received"] = check["received_time"]
        run["benchmark_known"] = check["known_at"]
    sources = ref.get("quote_origin", {}).get("origins", {})
    if sectors:
        # Only the private comparison copies get these keys. Bind the actual
        # upstream, not just the adapter's name. Never return receipt paths.
        run["_market_series"] = _fingerprint([
            normalized_id(market[k]["payload"]["upstream"]) if k in market else None
            for k in ("rotation", "context", "breadth")])
    if sources:
        run["quote_sources"] = sorted({_source(v["source"]) for v in sources.values()})
    for row in run["rows"]:
        entity = row["entity_id"]
        if "benchmark_source" in run and "clocks" in check:
            row["benchmark_clock"] = {k: check["clocks"][entity][k] for k in ("source_time", "received_time")}
            if "origins" in check:
                row["benchmark_clock"]["source"] = _source(check["origins"][entity]["source"])
        stock = stocks[entity]
        if sectors:
            origin = sources.get(entity, ref.get("quote_origin", {}))
            benchmark = ref.get("benchmark", {})
            independent = benchmark.get("origins", {}).get(entity, benchmark)
            bar = stock.get("bar", {})
            row["_stock_series"] = _fingerprint([
                normalized_id(name) if name else None for name in (
                    origin.get("upstream"), independent.get("upstream"), stock["source"],
                    bar.get("source"), bar.get("payload", {}).get("upstream"))])
        if snapshot(quotes[entity], stock, row.get("derived")) != row["snapshot_id"]:
            raise ValueError("证券证据与冻结快照不符")
        packet = quotes[entity]
        if "raw_close" in packet:
            packet, native = _exchange_close(packet)
            row.setdefault("bar", native["bar"])
        price = packet["payload"]
        close, prior = _price(price["close_cny_unadjusted"]), _price(price["reference_close_cny"])
        if ((price["entity_id"], price["trade_date"], price["batch_id"]) !=
                (entity, run["trade_date"], run["batch_id"])
                or packet["source"] != sources.get(entity, run)["source"]
                or packet["source"] != row.get("quote_source", run["source"])
                or packet["source_time"] != row["source_time"] or packet["received_time"] != row["received_time"]
                or close != _price(ref["closes"][entity]) or prior != _price(ref["reference_closes"][entity])
                or not isinstance(row["price"], str) or not isinstance(row["prior"], str)
                or close != Decimal(row["price"]) or prior != Decimal(row["prior"])):
            raise ValueError("留档收盘、参考前收或行情时间与冻结证据不符")
        if "quote_source" in row:
            row["quote_source"] = _source(row["quote_source"])
        row["stock_evidence"] = {"source": _source(stock["source"]), "known_at": stock["known_at"]}
        notices = stock.get("announcements") or {}
        state, reason = {name: (status, text) for name, status, text in row["risk"]}["公告"]
        # Keep the same scope as the frozen verdict. A hard block lists only
        # the triggering notices, not every title in the private input.
        events = []
        for item in notices.get("items", []):
            title = item.get("title")
            if (state in ("block", "clear") and item.get("blocked") is (state == "block")
                    and isinstance(title, str) and title and title in reason):
                events.append({"title": title, "published_at": item["published_at"],
                               "known_at": item["known_at"]})
        row["announcement_evidence"] = {"source": _source(notices.get("source")), "events": events}


def _trim(run):
    # Historical comparisons use bars, not recorded minute curves, book
    # levels or the detailed breakdown of each strategy. Keep the original
    # risk state, keys, source timestamps, prices, and adjustment chain.
    if run.get("excluded") and run.get("session_evidence"):
        from .facts import complete_traded_scope
        run["_cycle_scope"] = complete_traded_scope(run)
    run.pop("session_evidence", None)
    run.pop("next_session", None)
    run.pop("market_view", None)
    for row in run["rows"]:
        for field in ("minutes", "book", "rules", "partial_rules", "reasons", "measurements"):
            row.pop(field, None)


def _sector_history(con, target, *, access_at=None, before_id=None):
    # Follow the declared chain only. A split batch on one date is ambiguous.
    # The rotation projection still checks the exchange calendar and cutoffs.
    cutoff = _utc(target["as_of"])
    access = _utc(access_at) if access_at is not None else cutoff
    current = target
    while day := (current.get("rotation_evidence") or {}).get("previous_trade_date"):
        if day >= current["trade_date"]:
            return
        # A backfilled batch may have an earlier exchange stamp. It was not
        # available in the archive transaction that froze this close.
        ids = con.execute("""SELECT id FROM runs WHERE mode=? AND trade_date=? AND as_of<=?
                              AND (? IS NULL OR id<?)""",
                          (target["mode"], day, cutoff, before_id, before_id))
        through = _utc(current.get("verified_at", current["as_of"]))
        prior = None
        for key, in ids:
            candidate, = _checked_runs(con, key)
            if _utc(candidate.get("verified_at", candidate["as_of"])) > through:
                continue
            if target["mode"] == "daily" and (not candidate.get("authorization_until")
                                               or _utc(candidate["authorization_until"]) <= access):
                return
            if prior is not None:
                return
            prior = candidate
        if prior is None:
            return
        current = prior
        _trim(current)
        project_evidence(current, sectors=True)
        yield current
