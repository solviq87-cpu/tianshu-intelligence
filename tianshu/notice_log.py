"""Append-only receipt evidence. Never store access tokens, addresses or message text."""
from datetime import timedelta
from hashlib import sha256
import json
import re

from contracts.observation import parse_timestamp
from .facts import _canonical, _check, _fingerprint, _utc

_NEXT = {None: {"queued", "reserved", "expired"}, "queued": {"reserved", "expired"}, "expired": set(),
         "reserved": {"outcome", "receipt"},
         "outcome": {"receipt"}, "receipt": set()}
_STATES = {"accepted": "网关受理", "failed": "失败", "unknown": "状态未知"}


def _exists(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='notice_steps'").fetchone()


def create_steps(con):
    con.execute("""CREATE TABLE IF NOT EXISTS notice_steps(
        event INTEGER NOT NULL REFERENCES notice_events(id),stage TEXT NOT NULL,
        at TEXT NOT NULL,record TEXT NOT NULL,digest TEXT NOT NULL,PRIMARY KEY(event,stage))""")


def append_step(con, event, stage, at, data):
    _check(con.in_transaction, "通知证据须与状态同事务留存")
    create_steps(con)
    origin, = con.execute("SELECT digest FROM notice_events WHERE id=?", (event,)).fetchone()
    last = con.execute("SELECT stage,at,digest FROM notice_steps WHERE event=? ORDER BY rowid DESC LIMIT 1",
                       (event,)).fetchone()
    instant = _utc(at)
    _check(stage in _NEXT[last[0] if last else None] and (not last or last[1] <= instant),
           "通知证据不能倒序、覆盖或重复")
    entry = (event, stage, instant, _canonical(data))
    digest = _fingerprint([last[2] if last else origin, *entry])
    con.execute("INSERT INTO notice_steps VALUES(?,?,?,?,?)", (*entry, digest))


def traces(con):
    if not _exists(con):
        return {}
    records, tail, states = {}, {}, {}
    for event, stage, stamp, raw, digest, original, known, state, channel, updated in con.execute("""
            SELECT t.*,e.digest,e.known_at,d.state,d.channel,d.updated FROM notice_steps t
            LEFT JOIN notice_events e ON e.id=t.event LEFT JOIN notice_status d ON d.event=e.id
            ORDER BY t.rowid"""):
        last, prior, previous = tail.get(event, (None, known, original))
        _check(original and stage in _NEXT[last] and prior <= stamp == _utc(stamp)
               and digest == _fingerprint([previous, event, stage, stamp, raw]),
               "通知时序或关联原件已改变")
        data = json.loads(raw)
        _check(isinstance(data, dict), "通知证据缺失")
        if stage == "expired":
            _check(state in (None, "已入队") and data.keys() == {"expires_at"}
                   and known < _utc(data["expires_at"]) <= stamp, "通知过期证据与时序或占用状态不符")
        elif stage == "reserved":
            _check(data["channel"] == channel and known <= data["approved_at"] <= stamp,
                   "通知授权、对象或时点不符")
            if {"window", "window_at", "window_end"}.intersection(data):
                _check(re.fullmatch("[a-f0-9]{64}", data["window"])
                       and _utc(data["window_at"]) == data["window_at"] < known
                       and stamp < data["window_end"] == _utc(data["window_end"]),
                       "自动派发的本人授权范围或时点不符")
            states[event] = "派发中"
        elif stage == "outcome":
            _check(data["operation"] in _STATES and ((data["operation"] == "unknown" and data["started_at"] is None)
                   or prior <= data["started_at"] <= stamp),
                   "网关记录与派发次序不符")
            reserved = records[event]["reserved"][1]
            if "window" in reserved and data["started_at"] is not None:
                _check(data["started_at"] < reserved["window_end"], "派发时刻超过自动授权截止")
            states[event] = _STATES[data["operation"]]
        elif stage == "receipt":
            _check(states[event] != "失败", "明确失败的通知不能确认实收")
            states[event] = "实收证据已核"
        if event in states:
            _check(updated >= stamp, "通知状态早于最后一次证据")
        tail[event] = stage, stamp, digest
        records.setdefault(event, {})[stage] = (stamp, data)
    for event, expected in states.items():
        state, updated = con.execute("SELECT state,updated FROM notice_status WHERE event=?", (event,)).fetchone()
        _check(state == expected and updated == tail[event][1], "通知状态与回执不符")
    return records


def public_steps(steps, instant):
    result = {stage: at for stage, (at, _) in steps.items() if at <= instant}
    if "reserved" in result:
        data = steps["reserved"][1]
        result.update(approved=data["approved_at"], confirmed=data["confirmed_at"], source=data["source_at"])
        if "window" in data:
            result["window"] = data["window_at"]
    if "outcome" in result:
        data = steps["outcome"][1]
        result["accepted"] = data["operation"] == "accepted"
        if data["started_at"] is not None:
            result["started"] = data["started_at"]
    return result


def measurements(con, now):
    result = {k: [] for k in ("source_to_decision", "decision_to_queue", "queue_to_dispatch",
                               "dispatch_to_gateway", "gateway_to_confirmation")}
    for record in traces(con).values():
        values = public_steps(record, _utc(now))
        if not values.get("accepted"):
            values.pop("outcome", None)
        for label, a, b in (("source_to_decision", "source", "confirmed"),
                            ("decision_to_queue", "confirmed", "queued"),
                            ("queue_to_dispatch", "queued", "started"),
                            ("dispatch_to_gateway", "started", "outcome"),
                            ("gateway_to_confirmation", "outcome", "receipt")):
            if a in values and b in values and values[b] >= values[a]:
                span = parse_timestamp(values[b]) - parse_timestamp(values[a])
                result[label].append(span / timedelta(milliseconds=1))
    return result


def change_reference(target, origin, event):
    """Keep pre-existing same-signal proofs stable and bind cross-day changes to both records."""
    return _fingerprint([target, event] if target == origin else [target, origin, event])


def _identity(ref):
    return sha256(ref.encode()).hexdigest()


def linked_change(con, signal, digest, known):
    """Look up the one source bound to this version, including an earlier day's chain."""
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='news_events'").fetchone():
        return None
    for origin, root, raw, grant in con.execute("""SELECT e.signal_id,e.root_id,e.record,e.authorization FROM news_events e
             JOIN signals s ON e.mode=s.mode AND e.signal_id=s.signal_id
             JOIN signals t ON t.mode=s.mode AND t.entity_id=s.entity_id AND t.trade_date>=s.trade_date
             WHERE e.mode='daily' AND t.signal_id=? AND e.imported_at=?""", (signal, known)):
        event = json.loads(raw)
        if _identity(change_reference(signal, origin, event)) == digest:
            return dict(signal_id=origin, root_id=root, event_id=event["event_id"],
                        published_at=_utc(event["published_at"]), valid_until=_utc(json.loads(grant)["valid_until"]))
    return None


def expire_changes(con, instant, deadlines=None):
    """Only expire an unclaimed version, never the daily review or later revisions."""
    query = """SELECT e.id,s.signal_id,e.digest,e.known_at FROM notice_events e
        JOIN reviews v ON v.signal=e.signal JOIN signals s ON s.id=v.signal
        LEFT JOIN notice_status d ON d.event=e.id
        WHERE e.version>1 AND v.expired=0 AND e.known_at<=?
        AND (d.state IS NULL OR d.state='已入队')
        AND NOT EXISTS (SELECT 1 FROM notice_events n WHERE n.signal=e.signal AND n.version>e.version)"""
    if _exists(con):
        query += " AND NOT EXISTS (SELECT 1 FROM notice_steps t WHERE t.event=e.id AND t.stage='expired')"
    for event, key, digest, known in con.execute(query, (instant,)).fetchall():
        origin = linked_change(con, key, digest, known)
        if origin and origin["valid_until"] <= instant:
            append_step(con, event, "expired", instant, {"expires_at": origin["valid_until"]})
        elif origin and deadlines is not None:
            # Reuse the verified link. This deadline concerns the notification,
            # never the eligibility of the underlying daily decision.
            deadlines[key] = parse_timestamp(origin["valid_until"])
