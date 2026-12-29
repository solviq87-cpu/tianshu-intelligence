"""Local crossings between consecutive published observations of one watch."""
import json

from .archive import _utc
from .pipeline import _canonical, _check, _fingerprint
from .tracking import _declarations, _present, crossings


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
        day, batch, cutoff, _, raw, _ = previous
        old = json.loads(raw)
        if (old and scope[:2] == (day, batch) and old["phase"] == sample["phase"]
                and _utc(old["source_time"]) < _utc(sample["source_time"]) < _utc(old["valid_until"])
                and _utc(sample["received_time"]) > cutoff):
            return next(crossings(watch, old, sample), ("follow", None))
    return "start", None


def _proof(entry, previous, declaration, capture):
    return _fingerprint([*entry, previous[-1] if previous else None, declaration, capture])


def capture_watch(con, view, now, capture_digest):
    """Bind the current projection to the declaration in the capture transaction."""
    if not _present(con) or view["mode"] != "intraday":
        return
    _check(con.in_transaction, "盘中价格提醒须与原到件同一事务")
    current = {data["entity_id"]: (data, digest)
               for data, digest in _declarations(con, daily=True) if "watch" in data}
    if not current:
        return
    rows = {r["entity_id"]: r for r in view["rows"]}
    scope = view["trade_date"], view["batch_id"], _utc(view["as_of"])
    instant = _utc(now)
    ready = False
    for entity, (change, digest) in current.items():
        watch = change["watch"]
        if (not watch["active"] or watch["above"] is None and watch["below"] is None
                or change["recorded_at"] > scope[2]):
            continue
        if not ready:
            _create(con)
            ready = True
        key = change["change_id"]
        previous = con.execute("""SELECT trade_date,batch_id,as_of,checked_at,sample,digest FROM watch_ticks
                                WHERE mode='daily' AND change_id=? ORDER BY rowid DESC LIMIT 1""",
                               (key,)).fetchone()
        sample = _sample(view, rows.get(entity), change)
        raw = _canonical(sample)
        if not previous and sample is None:
            continue
        if previous and (scope[2] <= previous[2] or raw == previous[4] and
                         (sample is None or scope[:2] == previous[:2])):
            continue
        kind, _ = _compare(watch, scope, sample, previous)
        entry = ("daily", key, "intraday", *scope, instant, kind, raw)
        con.execute("INSERT INTO watch_ticks VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (*entry, _proof(entry, previous, digest, capture_digest)))


def intraday_alerts(con, history):
    """Verify compact links, leaving private authorizations and raw inputs in storage."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='watch_ticks'").fetchone():
        return
    changes = {c["change_id"]: c for (mode, _), revisions in history.items()
               if mode == "daily" for c in revisions if "watch" in c}
    previous = {}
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
        change, sample = changes[key], json.loads(raw)
        _check(change["watch"]["active"] and change["recorded_at"] <= cutoff <= instant
               and (not prior or prior[2] < cutoff and prior[3] <= instant),
               "盘中提醒时点与关注记录不符")
        expected, reason = _compare(change["watch"], (day, batch, cutoff), sample, prior)
        _check(kind == expected, "盘中穿越与原始价格不符")
        previous[key] = day, batch, cutoff, instant, raw, digest
        if reason:
            yield dict(mode=mode, entity_id=change["entity_id"], name=change["name"],
                       signal_id=change["signal_id"], kind=kind, title="盘中价" + reason,
                       intraday=True, price=sample["price"], known_at=instant, source_time=sample["source_time"])
