"""One new, revocable recipient in the private owner vault. No credentials."""
from contextlib import closing
from datetime import time, timedelta
import json
import re
import secrets
import sqlite3

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .facts import _canonical, _check, _fingerprint, _text, _utc
from . import owner


TOPICS = {"official": "官方重要公告", "closing": "收盘复盘", "plan": "次日观察", "learning": "学习日报"}


class QuotaReached(ValueError):
    """Further jobs in this permission window cannot be sent."""


def channel_id(app, recipient):
    from .feishu import validate_destination
    validate_destination(app, recipient)
    return "owner:" + _fingerprint(["feishu", app, recipient])


def binding_terms(policy, app, recipient, now):
    flags = {"no_added_cost", "private_delivery_allowed", "new_owner_only_app"}
    _check(isinstance(policy, dict) and set(policy) - {"topics"} == flags | {
           "valid_until", "daily_limit", "quiet_hours", "evidence_ref"}
           and all(policy[k] is True for k in flags) and _text(policy["evidence_ref"])
           and type(policy["daily_limit"]) is int and 0 < policy["daily_limit"] < 2**53
           and parse_timestamp(policy["valid_until"]) > now,
           "须核实零新增费用、本人新通道、私密转发许可、有效期和额度")
    topics = policy.get("topics", [])
    _check(isinstance(topics, list) and all(isinstance(k, str) and k in TOPICS for k in topics)
           and len(set(topics)) == len(topics), "请核对可选通知范围，未订阅时使用空数组")
    quiet = policy["quiet_hours"]
    _check(isinstance(quiet, list) and all(isinstance(pair, list) and len(pair) == 2
           and all(isinstance(x, str) and re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", x) for x in pair)
           and pair[0] != pair[1] for pair in quiet), "请明确北京时间静默区间，未设置时使用空数组")
    return dict(channel=channel_id(app, recipient), daily_limit=policy["daily_limit"], topics=sorted(topics),
                valid_until=_utc(policy["valid_until"]), quiet_hours=quiet, approval=_fingerprint(policy))


def _binding(con, ident, now, *, include_paused=False):
    if not con.execute("SELECT 1 FROM sqlite_master WHERE name='notice_binding'").fetchone():
        return None
    row = con.execute("SELECT created,terms,digest FROM notice_binding WHERE slot=1").fetchone()
    if not row:
        return None
    created, raw, digest = row
    _check(_fingerprint([ident, created, raw]) == digest, "私密通道记录损坏")
    terms = json.loads(raw)
    if _utc(now) < created or _utc(now) >= terms["valid_until"]:
        con.execute("DELETE FROM notice_binding")
        return None
    if not include_paused and terms.get("paused"):
        return None
    return terms | dict(revision=digest, owner_ref=_fingerprint(ident))


def set_paused(db, revision, paused, code, now):
    """Rotate the revision even on resume. Never revive an old dispatch window."""
    action = "notice_pause" if paused else "notice_resume"
    with owner._confirmed(db, code, action, revision, now) as (con, ident):
        existing = _binding(con, ident, now, include_paused=True)
        _check(existing and existing["revision"] == revision and
               bool(existing.get("paused")) != paused, "状态已改变，请重新核对")
        terms = {k: v for k, v in existing.items() if k not in ("revision", "owner_ref", "paused")}
        # Old builds must not be able to match a paused destination either.
        if paused:
            terms["paused"] = True
            terms["channel"] = "paused:" + terms["channel"]
        else:
            _check(terms["channel"].startswith("paused:"), "暂停状态不符")
            terms["channel"] = terms["channel"][7:]
        created = _utc(now)
        raw = _canonical(terms | dict(nonce=secrets.token_hex(16)))
        con.execute("UPDATE notice_binding SET created=?,terms=?,digest=? WHERE slot=1",
                    (created, raw, _fingerprint([ident, created, raw])))


def active_binding(db, now, *, include_paused=False):
    if not owner.configured(db):
        return None
    with owner._access(db, now, "authenticate") as (con, identity, _):
        return _binding(con, identity[0], now, include_paused=include_paused)


def public_binding(db, now):
    """Read-only projection. Do not expire or alter the owner's binding on GET."""
    with owner._checked_storage():
        path, store, marker = owner._paths(db)
        with closing(sqlite3.connect(store.as_uri()+"?mode=ro",uri=True)) as con:
            con.execute("PRAGMA trusted_schema=OFF")
            con.execute("BEGIN")
            ident = owner._identity(con,path,marker)[0]
            if not con.execute("SELECT 1 FROM sqlite_master WHERE name='notice_binding'").fetchone():
                return {"state":"unbound"}
            row = con.execute("SELECT created,terms,digest FROM notice_binding WHERE slot=1").fetchone()
            if not row:
                return {"state":"unbound"}
            created, raw, digest = row
            _check(_fingerprint([ident,created,raw])==digest and created<=_utc(now),"通道状态待核")
            terms = json.loads(raw)
            end = _utc(terms["valid_until"])
            state = "expired" if end<=_utc(now) else "paused" if terms.get("paused") else "bound"
            _check(type(terms["daily_limit"]) is int and terms["daily_limit"]>0,"通道预算待核")
            return dict(state=state, valid_until=end, daily_limit=terms["daily_limit"])


def notice_revision(db, now):
    """Opaque change token for paired readers. Never inspect or consume a grant."""
    # A business restore must not hide an already consumed owner claim. Read
    # the audit cursor without starting an owner action or expiring tokens.
    with owner._checked_storage():
        path, store, marker = owner._paths(db)
        if not store.exists() and not marker.exists():
            return None
        with closing(sqlite3.connect(store.as_uri() + "?mode=ro", uri=True)) as con:
            con.execute("PRAGMA trusted_schema=OFF")
            con.execute("BEGIN")
            ident = owner._identity(con, path, marker)[0]
            change = con.execute("""SELECT rowid,at FROM audit WHERE success=1 AND at<=?
                AND (operation='notice_claim' OR (operation='consume_confirmation'
                     AND action IN ('notice_bind','notice_unbind','notice_pause','notice_resume')))
                ORDER BY rowid DESC LIMIT 1""", (_utc(now),)).fetchone()
            return _fingerprint([ident, *change]) if change else None


def window_terms(policy, binding, plan, now):
    """Narrow an existing personal binding. Never infer consent from a subscription."""
    flags = {"automatic_delivery_allowed", "private_delivery_allowed", "no_added_cost"}
    _check(binding and isinstance(policy, dict)
           and policy.keys() == flags | {"valid_until", "limit", "kinds", "evidence_ref"}
           and all(policy[k] is True for k in flags) and _text(policy["evidence_ref"])
           and type(policy["limit"]) is int and 0 < policy["limit"] <= binding["daily_limit"],
           "请核对自动派发的本人许可、私密转发权、免费额度和本次上限")
    kinds = policy["kinds"]
    grant = {k: plan[k] for k in ("batch_id", "sources", "evidence_ref", "local_analysis_and_archive", "valid_until")}
    grant["mode"] = "daily"
    allowed = {"selection"} | set(binding.get("topics", ()))
    events = None
    if "events" in plan:
        route = plan["routes"]["events"]
        events = dict(grant, sources=[route["source"], route["upstream"]],
                      official_sources=plan["events"]["official_sources"])
        allowed.update(("risk", "withdrawal", "correction", "recovery"))
    else:
        allowed.discard("official")
    study = _fingerprint(plan["study"]["grant"]) if "study" in plan else None
    if not study:
        allowed.discard("learning")
    _check(isinstance(kinds, list) and kinds and all(isinstance(k, str) and k in allowed for k in kinds)
           and len(set(kinds)) == len(kinds), "请核对通知类型、对应的采集许可和已订阅的摘要")
    end = parse_timestamp(policy["valid_until"])
    local = now.astimezone(CHINA)
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    _check(parse_timestamp(plan["valid_from"]) <= now < end <= parse_timestamp(plan["valid_until"])
           and end <= parse_timestamp(binding["valid_until"]), "自动派发须在采集和本人通道的许可时段内")
    return dict(revision=binding["revision"], owner_ref=binding["owner_ref"], day=local.date().isoformat(),
                daily=grant, events=events, study=study,
                end=_utc(min(end, midnight)), limit=policy["limit"], kinds=sorted(kinds),
                approval=_fingerprint(policy), profile=_fingerprint(plan), nonce=secrets.token_hex(16))


def replace_binding(db, policy, app, recipient, code, now):
    """A revoke and a new grant require different single-use owner actions."""
    if policy is None:
        current = active_binding(db, now, include_paused=True)
        _check(current, "尚无有效私密通道")
        target, action = current["revision"], "notice_unbind"
    else:
        terms = binding_terms(policy, app, recipient, now)
        target, action = _fingerprint(terms), "notice_bind"
    with owner._confirmed(db, code, action, target, now) as (con, ident):
        existing = _binding(con, ident, now, include_paused=True)
        if policy is None:
            _check(existing and existing["revision"] == target, "通道已变更")
            con.execute("DELETE FROM notice_binding")
            return
        _check(not existing, "已有有效绑定，请先核对并撤销旧绑定")
        con.execute("""CREATE TABLE IF NOT EXISTS notice_binding(
            slot INTEGER PRIMARY KEY CHECK(slot=1), created TEXT NOT NULL, terms TEXT NOT NULL, digest TEXT NOT NULL)""")
        created = _utc(now)
        raw = _canonical(terms | dict(nonce=secrets.token_hex(16)))
        con.execute("INSERT INTO notice_binding VALUES(1,?,?,?)", (created, raw, _fingerprint([ident, created, raw])))


def action_id(signal, version):
    return _fingerprint(["notice_claim", signal, version])


def claimed_actions(db, now):
    if not owner.configured(db):
        return set()
    with owner._access(db, now, "authenticate") as (con, _, _):
        return {row[0] for row in con.execute("SELECT target FROM audit WHERE operation='notice_claim' AND success=1")}


def protect_claim(db, policy, now, *, reserve=False, window=None):
    """An old business snapshot cannot spend the same owner's authorization twice.

    The vault retains only the opaque action fingerprint, never an outbox,
    portfolio, address or message. A failed business commit may consume the
    action, which is safer than replaying an uncertain external operation.
    """
    target = action_id(policy["signal_id"], policy["version"])
    midnight = now.astimezone(CHINA).replace(hour=0, minute=0, second=0, microsecond=0)
    with owner._access(db, now, "notice_claim" if reserve else "authenticate") as (con, identity, context):
        terms = _binding(con, identity[0], now)
        _check(terms and terms["revision"] == policy["revision"], "通道授权已撤销或改变")
        if window:
            _check(window["terms"]["revision"] == terms["revision"]
                   and window["at"] <= _utc(now) < window["terms"]["end"]
                   and con.execute("""SELECT 1 FROM audit WHERE operation='consume_confirmation' AND success=1
                                   AND action='notice_auto' AND target=? AND at=?""",
                                   (_fingerprint(window["terms"]), window["at"])).fetchone(),
                   "本次自动派发授权已失效")
            spent, = con.execute("""SELECT count(*) FROM audit WHERE operation='notice_claim'
                                 AND success=1 AND action='notice_auto' AND at>=?""", (window["at"],)).fetchone()
            if spent >= window["terms"]["limit"]:
                raise QuotaReached("本次自动派发额度已用完")
        _check(not con.execute("""SELECT 1 FROM audit WHERE operation='notice_claim' AND success=1
                              AND (target=? OR at>?) LIMIT 1""", (target, _utc(now))).fetchone(),
               "本人已占用此通知或本机发生回拨，禁止重复派发")
        count, = con.execute("""SELECT COUNT(*) FROM audit WHERE operation='notice_claim'
                              AND success=1 AND at>=? AND at<?""",
                             (_utc(midnight), _utc(midnight + timedelta(days=1)))).fetchone()
        if count >= terms["daily_limit"]:
            raise QuotaReached("当日本人核准额度已用完")
        if reserve:
            context.update(action="notice_auto" if window else "notice_send", target=target)


def private_policy(db, signal_id, version, app, recipient, now):
    terms = active_binding(db, now)
    _check(terms and terms["channel"] == channel_id(app, recipient), "目的地与本人私密通道不符或授权已到期")
    local = now.astimezone(CHINA)
    minute = local.time().replace(second=0, microsecond=0)
    # An authorised operation cannot wait through a quiet interval or cross
    # into a new trading date, even when the vault check itself blocks.
    until = min(parse_timestamp(terms["valid_until"]),
                local.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1))
    for start, end in terms["quiet_hours"]:
        start, end = time.fromisoformat(start), time.fromisoformat(end)
        quiet = start <= minute < end if start < end else minute >= start or minute < end
        _check(not quiet, "本人已设置此时段静默")
        if start > minute:
            until = min(until, local.replace(hour=start.hour, minute=start.minute, second=0, microsecond=0))
    return dict(new_private_binding=True, owner_approved=True, signal_id=signal_id, version=version, quiet=False,
                topics=terms.get("topics", []), dispatch_until=_utc(until),
                **{k: terms[k] for k in ("revision", "channel", "valid_until", "daily_limit", "owner_ref")})
