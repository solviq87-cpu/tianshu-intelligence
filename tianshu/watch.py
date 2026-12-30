"""Local crossings between consecutive published observations of one watch."""
from decimal import Decimal
import json

from contracts.observation import parse_timestamp
from .journal import _checked_runs, _utc
from .facts import _canonical, _check, _fingerprint
from .positions import (_basis_changes, _declarations, _pending_basis, _present,
                        _quotes, crossings, reentry_ready)


def _create(con):
    con.execute("""CREATE TABLE IF NOT EXISTS watch_ticks(
        mode TEXT NOT NULL CHECK(mode='daily'), change_id TEXT NOT NULL,
        capture_mode TEXT NOT NULL CHECK(capture_mode='intraday'),
        trade_date TEXT NOT NULL, batch_id TEXT NOT NULL, as_of TEXT NOT NULL, checked_at TEXT NOT NULL,
        kind TEXT NOT NULL, sample TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(mode,change_id,trade_date,batch_id,as_of),
        FOREIGN KEY(mode,change_id) REFERENCES tracking_changes(mode,change_id),
        FOREIGN KEY(capture_mode,trade_date,batch_id,as_of) REFERENCES captures(mode,trade_date,batch_id,as_of))""")


def _sample(view, row, change):
    if (not row or row["name"] != change["name"] or not view["time_proof"]["valid"]
            or not row["timely"] or row["status"] != "观察" or row["kind"] not in ("matched", "trade")
            or _utc(row["source_time"]) < change["recorded_at"]):
        return None
    return {k: row[k] for k in ("price", "source_time", "received_time", "valid_until", "observation_id")} | {
        "phase": view["phase"]}


def _compare(watch, scope, sample, previous):
    """No implied crossing over a gap, revision, phase boundary or late receipt."""
    if sample is None:
        return "gap", None
    if previous:
        day, batch, cutoff, _, old, _ = previous
        if (old and scope[:2] == (day, batch) and old["phase"] == sample["phase"]
                and _utc(old["source_time"]) < _utc(sample["source_time"]) < _utc(old["valid_until"])
                and _utc(sample["received_time"]) > cutoff):
            return next(crossings(watch, old, sample), ("follow", None))
    return "start", None


def _unpack(raw):
    data = json.loads(raw)
    if isinstance(data, dict) and "reentry_v1" in data:
        _check(data.keys() == {"sample", "reentry_v1"} and isinstance(data["reentry_v1"], dict),
               "盘中提醒版本或状态不符")
        return data["sample"], data["reentry_v1"]
    return data, None  # Existing, unfiltered history must remain verifiable as written.


def _admit(watch, state, kind, reason, sample, instant):
    """Advance only this declaration's same-day state, including suppressed crossings."""
    if kind in ("gap", "start"):
        # No reset price survives an interruption or a switch of batch/phase.
        for trigger in state.values():
            if trigger:
                trigger["reset"] = sample["price"] if sample else None
        return kind, None
    policy = watch.get("reentry")
    if not policy:
        # Without measurements only a separately declared opposite crossing
        # ends the current episode. A move back inside the band does not.
        if reason:
            if kind in state:
                return "suppressed_" + kind, None
            state.clear()
            state[kind] = {}
        return kind, reason
    for side, last in state.items():
        if side != kind:
            choose = min if side == "above" else max
            last["reset"] = choose(sample["price"], last["reset"] or sample["price"], key=Decimal)
    if reason:
        if last := state.get(kind):
            reset, last["reset"] = last["reset"], None
            # Both source time and local decision time must have advanced.
            if not all(reentry_ready(policy, kind, watch[kind], parse_timestamp(last[field]),
                                     reset, parse_timestamp(at))
                       for field, at in (("source_time", sample["source_time"]), ("at", instant))):
                return "suppressed_" + kind, None
        state[kind] = dict(source_time=sample["source_time"], at=instant, reset=None)
    return kind, reason


def _proof(entry, previous, declaration, capture):
    return _fingerprint([*entry, previous[-1] if previous else None, declaration, capture])


def _close_names(con, entities, cutoff):
    """Look up one closing identity per security using the daily window index."""
    latest = {}
    for entity, run_id in con.execute("""SELECT s.entity_id,s.run_id FROM signals s JOIN runs r ON r.id=s.run_id
            WHERE s.mode='daily' AND r.as_of<=? ORDER BY s.trade_date DESC""", (cutoff,)):
        if entity in entities:
            latest.setdefault(entity, run_id)
            if len(latest) == len(entities):
                break
    names = {}
    for run_id in set(latest.values()):
        run, = _checked_runs(con, run_id)
        for row in run["rows"]:
            if latest.get(row["entity_id"]) == run_id:
                names[row["entity_id"]] = row["name"]
    return names


def capture_watch(con, view, now, capture_digest):
    """Bind the current projection to the declaration in the capture transaction."""
    if not _present(con) or view["mode"] != "intraday":
        return
    _check(con.in_transaction, "盘中价格提醒须与原到件同一事务")
    current = {data["entity_id"]: (data, digest)
               for data, digest in _declarations(con, daily=True) if "watch" in data}
    scope = view["trade_date"], view["batch_id"], _utc(view["as_of"])
    instant = _utc(now)
    active = {}
    for entity, (change, digest) in current.items():
        watch = change["watch"]
        if (not watch["active"] or watch["above"] is None and watch["below"] is None
                or change["recorded_at"] > scope[2]):
            continue
        active[entity] = change, digest
    if not active:
        return
    _create(con)
    rows = {r["entity_id"]: r for r in view["rows"]}
    names = _close_names(con, active, scope[2])
    quotes = None
    for entity, (change, digest) in active.items():
        watch = change["watch"]
        key = change["change_id"]
        previous = con.execute("""SELECT trade_date,batch_id,as_of,checked_at,sample,digest FROM watch_ticks
                                WHERE mode='daily' AND change_id=? ORDER BY rowid DESC LIMIT 1""",
                               (key,)).fetchone()
        sample = _sample(view, rows.get(entity), change) if names.get(entity) == change["name"] else None
        if not previous and sample is None:
            continue
        state = {}
        if previous:
            old, prior = _unpack(previous[4])
            previous = (*previous[:4], old, previous[5])
            if scope[2] <= previous[2] or old == sample and (sample is None or scope[:2] == previous[:2]):
                continue
            if previous[0] == scope[0]:
                if prior is None:
                    # First capture after upgrade: carry forward the last old crossing.
                    last = con.execute("""SELECT kind FROM watch_ticks WHERE mode='daily' AND change_id=?
                        AND trade_date=? AND kind IN ('above','below') ORDER BY rowid DESC LIMIT 1""",
                        (key, scope[0])).fetchone()
                    prior = {last[0]: {}} if last else {}
                state = prior
        kind, reason = _compare(watch, scope, sample, previous)
        if reason:
            # Resolve history only for a possible alert, once per capture.
            if quotes is None:
                quotes = _quotes(con)
                basis = _basis_changes(quotes)
            if _pending_basis(change, quotes, basis, scope[2]):
                sample, kind, reason = None, "gap", None
        kind, _ = _admit(watch, state, kind, reason, sample, instant)
        raw = _canonical(dict(sample=sample, reentry_v1=state))
        entry = ("daily", key, "intraday", *scope, instant, kind, raw)
        con.execute("INSERT INTO watch_ticks VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (*entry, _proof(entry, previous, digest, capture_digest)))


def intraday_alerts(con, history, quotes, basis):
    """Verify compact links, leaving private authorizations and raw inputs in storage."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='watch_ticks'").fetchone():
        return
    changes = {c["change_id"]: c for (mode, _), revisions in history.items()
               if mode == "daily" for c in revisions if "watch" in c}
    previous, states = {}, {}
    for record in con.execute("""SELECT t.*,d.digest,c.digest FROM watch_ticks t
            LEFT JOIN tracking_changes d ON d.mode=t.mode AND d.change_id=t.change_id
            LEFT JOIN captures c ON c.mode=t.capture_mode AND c.trade_date=t.trade_date
                AND c.batch_id=t.batch_id AND c.as_of=t.as_of ORDER BY t.rowid"""):
        *entry, digest, declaration, capture = record
        mode, key, purpose, day, batch, cutoff, instant, kind, raw = entry
        prior = previous.get(key)
        _check(mode == "daily" and purpose == "intraday" and declaration and capture and key in changes
               and _proof(entry, prior, declaration, capture) == digest,
               "盘中提醒与当时的申报或行情原件不符")
        change = changes[key]
        sample, frozen = _unpack(raw)
        _check(change["watch"]["active"] and change["recorded_at"] <= cutoff <= instant
               and (not prior or prior[2] < cutoff and prior[3] <= instant),
               "盘中提醒时点与关注记录不符")
        expected, reason = _compare(change["watch"], (day, batch, cutoff), sample, prior)
        if not prior or prior[0] != day:
            states[key] = {}
        if frozen is not None:
            expected, reason = _admit(change["watch"], states[key], expected, reason, sample, instant)
            _check(frozen == states[key], "盘中提醒重入状态与原报价不符")
        elif reason:
            states[key] = {expected: {}}
        _check(kind == expected, "盘中穿越与原始价格不符")
        previous[key] = day, batch, cutoff, instant, sample, digest
        if reason:
            # Verify old samples as written, then suppress an alert if its
            # contemporary close disagreed with the declaration.
            name = next((row["name"] for (purpose, _), (run, row) in quotes.items()
                         if purpose == "daily" and row["entity_id"] == change["entity_id"]
                         and _utc(run["as_of"]) <= cutoff), None)
            if name != change["name"] or _pending_basis(change, quotes, basis, cutoff):
                continue
            alert_id = _fingerprint([change["signal_id"], key, day, kind, declaration, sample["observation_id"]])
            yield dict(mode=mode, entity_id=change["entity_id"], name=change["name"], alert_id=alert_id,
                       signal_id=change["signal_id"], kind=kind, title="盘中价" + reason,
                       intraday=True, price=sample["price"], known_at=instant, source_time=sample["source_time"])
