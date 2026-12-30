"""Read and verify frozen intraday receipts without invoking any writer or scheduler."""

from decimal import Decimal
import json

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .facts import _check, _fingerprint, _utc
from .session import _SCREEN_FIELDS, market_phase


def _decode(record):
    mode, day, batch, cutoff, digest, frozen = record
    data, permit = json.loads(frozen, parse_float=Decimal)
    _check(_fingerprint([data, permit]) == digest and
           (data["mode"], data["trade_date"], data["batch_id"], _utc(data["as_of"])) ==
           (mode, day, batch, cutoff), "盘中留档索引或原件摘要不符")
    return data, permit


def _screens_exist(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='session_screens'").fetchone()


def _read_screen(key, digest, frozen, proof):
    _check(frozen and proof == _fingerprint([*key, digest, frozen]), "盘中筛选留档缺失或与原回包不符")
    return json.loads(frozen)


def reconcile_screen(con, session, packet, kind, cutoff):
    """Require a matching close receipt to agree with the original scan."""
    if not session or not _screens_exist(con):
        return None
    data = packet["payload"]
    mode = "intraday" if session["mode"] == "daily" else session["mode"]
    record = con.execute("""SELECT s.*,c.digest,c.frozen FROM session_screens s JOIN captures c
            USING(mode,trade_date,batch_id,as_of) WHERE s.mode=? AND s.trade_date=? AND s.batch_id=?
            AND s.as_of<=? AND s.kind=? AND s.captured_at=?""",
            (mode, session["trade_date"], session["batch_id"], _utc(session["as_of"]),
             kind, _utc(parse_timestamp(data["captured_at"])))).fetchone()
    if not record:
        return None
    screen = _read_screen(record[:6], record[8], *record[6:8])
    _check(_utc(screen["checked_at"]) <= _utc(cutoff), "原筛选在收盘判定时尚未留存")
    original, _ = _decode((*record[:4], *record[8:]))
    p = original["screen"]["payload"]
    if kind == "momentum" and p["quotes"]:
        for quote in p["quotes"]["items"]:
            quote.pop("observation_id", None)
    _check(all(data[k] == p[k] for k in _SCREEN_FIELDS[kind] | {"universe_count", "observed_count"}),
           "盘中筛选与收盘同刻对账原件不符")
    return screen


def _refresh_state(con, scope):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='local_refresh'").fetchone():
        return None, None
    record = con.execute("SELECT digest,frozen FROM local_refresh WHERE trade_date=? AND batch_id=?", scope).fetchone()
    if not record:
        return None, None
    digest, frozen = record
    _check(digest == _fingerprint([*scope, frozen]), "本地调度留档损坏")
    return json.loads(frozen), digest


def last_refresh(con, record, permit, now):
    """Join the scheduler only to this exact live capture, within the same read."""
    if record[0] != "intraday":
        return None
    data, _ = _refresh_state(con, record[1:3])
    if (data and data["capture"] == record[4] and parse_timestamp(data["checked_at"]) <= now
            and now < parse_timestamp(permit["valid_until"])
            and permit["calendar"]["phase"] == market_phase(now)
            and record[1] == now.astimezone(CHINA).date().isoformat()):
        return data["summary"]
    return None
