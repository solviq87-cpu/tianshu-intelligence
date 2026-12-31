"""Owner-only local review ledger. This module never contacts a provider."""

from math import ceil
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, normalized_id
from .journal import _checked_runs, _transaction, _utc
from .events import check_events, event_holds
from .notice_log import _exists as has_steps, _identity, expire_changes, linked_change, public_steps
from .notice_queue import (_LABELS, _entries, _present, capture_reviews, check_outbox,
                           create_queue, record_change)
from .notice_binding import TOPICS, action_id, active_binding, claimed_actions
from . import notice_topics
from .session_receipt import reviewable_origin, signal_chain
from .review import session_blocks

_TRANSITIONS = {"派发中": {"accepted": "网关受理", "failed": "失败", "unknown": "状态未知"},
                "网关受理": {"receipt": "实收证据已核", "failed": "失败", "unknown": "状态未知"},
                "状态未知": {"receipt": "实收证据已核", "accepted": "网关受理", "failed": "失败"}}


def apply_delivery(con, runs, now, db):
    """Overlay the current version only. An expired review can never be revived."""
    if not _present(con) or not any(run["mode"] == "daily" for run in runs):
        return
    claims = claimed_actions(db, now)
    if (not claims and not con.execute("SELECT 1 FROM notice_status LIMIT 1").fetchone()
            and not (has_steps(con) and con.execute("SELECT 1 FROM notice_steps WHERE stage='expired' LIMIT 1").fetchone())):
        return
    steps = check_outbox(con)
    latest = {signal: values for signal, *values in con.execute("""
        SELECT s.signal_id,e.kind,d.state,d.updated,e.version,e.id,e.known_at FROM notice_events e
        LEFT JOIN notice_status d ON e.id=d.event JOIN signals s ON s.id=e.signal
        WHERE NOT EXISTS(SELECT 1 FROM notice_events newer WHERE newer.signal=e.signal
                           AND newer.version>e.version)""")}
    instant = _utc(now)
    for run in runs:
        if run["mode"] != "daily":
            continue
        for row in run["rows"]:
            item = latest.get(row["signal_id"])
            if not item:
                continue
            kind, state, updated, version, event, known = item
            if known > instant:
                if row["notification"] == "待审核":
                    row["notification"] = "暂停待核"
                continue
            if state in (None, "已入队") and action_id(row["signal_id"], version) in claims:
                state, updated = "已占用，结果待核", instant
            elif "expired" in steps.get(event, {}):
                state, updated = "已过期", instant
            if state is None:
                continue
            if updated > instant:
                state = "暂停待核"
            if row["notification"] == "已过期":
                if state != "已入队":
                    row["delivery_state"] = state
                continue
            if kind == "selection" and row.get("event_hold"):
                continue
            row["notification"] = state if kind == "selection" else _LABELS[kind] + " · " + state


def public_outbox(db, now, demo):
    """Expose only local review state, never account, receipt or original evidence data."""
    result = {"enabled": False, "reason": "本人私密通道未启用", "items": []}
    if demo or not db.exists():
        return result
    claims = claimed_actions(db, now)
    binding = active_binding(db, now)
    if binding:
        result.update(enabled=True, reason="已绑定本人私聊，未单独核准的记录须在终端逐条确认")
    with _transaction(db, now) as (con, instant):
        unproven = set()
        legacy = set()
        for run in _checked_runs(con):
            if run["mode"] == "daily" and not run.get("authorization_until"):
                unproven.update(r["signal_id"] for r in run["rows"])
                legacy.add((run["trade_date"], run["batch_id"]))
        capture_reviews(con, instant)
        steps = check_outbox(con)
        check_events(con)
        latest = {}
        holds = event_holds(con, now)
        stopped = session_blocks(con)
        progress = {event: (state, updated) for event, state, updated in
                    con.execute("SELECT event,state,updated FROM notice_status")}
        for signal, key, entity, day, start, end, expired, event, version, kind, digest, known, _ in _entries(con):
            if start > instant:
                continue
            if signal in latest:
                latest[signal]["state"] = "已撤回" if kind == "withdrawal" else "已被更新"
            # A clock rollback must never revive an earlier opportunity.
            if known > instant:
                continue
            origin = linked_change(con, key, digest, known) if kind != "selection" else None
            if origin:
                end = min(end, origin.pop("valid_until"))
                expired = expired or instant >= end or "expired" in steps.get(event, {})
            state = "已过期" if expired else "暂停待核" if kind == "review" else "待审核"
            if kind == "selection" and key in holds and not expired:
                state = "风险拦截" if holds[key] == "block" else "暂停待核"
            last, updated = progress.get(event, (None, None))
            if last in (None, "已入队") and action_id(key, version) in claims:
                state = "已占用，结果待核"
            elif last and (not expired or last != "已入队"):
                state = last if updated <= instant else "暂停待核"
            if key in unproven and state in ("待审核", "已入队"):
                state = "许可期限待核"
            if kind in ("selection", "recovery") and key in stopped and state in ("待审核", "已入队"):
                state = "风险拦截"
            item = dict(signal_id=key, entity_id=entity, trade_date=day, version=version,
                        known_at=known, expires_at=end, kind=_LABELS[kind], state=state,
                        last_state=last if last and updated <= instant else None,
                        timings=public_steps(steps.get(event, {}), instant))
            if origin:
                item["origin"] = origin
            latest[signal] = item
            result["items"].append(item)
        result["items"].extend(_session_items(con, instant, steps))
        result["items"].extend(notice_topics.public_items(con, instant, binding, holds, claims, steps, legacy))
        result["items"].sort(key=lambda r: (r["known_at"], r["version"]), reverse=True)
        # Daily signals and their revisions already refresh with the stock view.
        # Only this page needs the local binding and optional subscription cutoffs.
        due = [r["expires_at"] for r in result["items"] if ("topic_id" in r or r.get("intraday"))
               and r["state"] in ("待审核", "已入队") and r["expires_at"] > instant]
        if binding:
            due.append(binding["valid_until"])
        if due:
            result["refresh_after_ms"] = ceil((parse_timestamp(min(due)) - now).total_seconds() * 1000)
    return result


def _transition(con, signal_id, version, operation, now, policy=None, *, proof=None):
    """Apply an independently verified owner/gateway event in one transaction.

    Only the owner-controlled application constructs the policy or acknowledgment.
    The browser has no access to these operations.
    """
    if not con.in_transaction:
        raise ValueError("通知状态变化须在单写事务中完成")
    for _ in _checked_runs(con):
        pass
    instant = _utc(now)
    if operation in ("approve", "claim") and _present(con):
        expire_changes(con, instant)
    steps = check_outbox(con)
    day = now.astimezone(CHINA).date().isoformat()
    topic = notice_topics.TOPIC_ID.fullmatch(signal_id) if isinstance(signal_id, str) else None
    row = notice_topics.transition_row(con, signal_id, version) if topic else con.execute("""SELECT e.id,e.kind,e.known_at,v.expires_at,v.expired,
                     (SELECT MAX(version) FROM notice_events WHERE signal=s.id),s.trade_date
        FROM signals s JOIN reviews v ON v.signal=s.id JOIN notice_events e ON e.signal=s.id
        JOIN notice_jobs j ON j.event=e.id AND j.target='owner'
        WHERE s.mode='daily' AND s.signal_id=? AND e.version=?""", (signal_id, version)).fetchone()
    if not row or type(version) is not int:
        raise ValueError("无此有效待审版本")
    event, kind, known, end, expired, latest, trade_day = row
    previous = con.execute("SELECT state,channel,updated FROM notice_status WHERE event=?", (event,)).fetchone()
    state, channel, updated = previous or ("待审核", None, known)
    if instant < updated:
        raise ValueError("不能回拨通知状态")
    if operation in ("approve", "claim"):
        if "expired" in steps.get(event, {}):
            return "已过期"
        if expired or instant >= end or day != trade_day:
            if topic:
                con.execute("UPDATE notice_topics SET expired=1 WHERE event=?", (event,))
            else:
                con.execute("UPDATE reviews SET expired=1 WHERE signal IN "
                            "(SELECT signal FROM notice_events WHERE id=?)", (event,))
            return "已过期"
        if (version != latest or kind == "review"
                or kind in ("selection", "recovery") and signal_id in session_blocks(con, signal_id)
                or kind == "selection" and signal_id in event_holds(con, now)):
            return "版本已变更或资格待核"
        if (operation == "approve" and previous) or (operation == "claim" and state != "已入队"):
            return state
        if (not isinstance(policy, dict) or policy.get("new_private_binding") is not True
                or kind in TOPICS and kind not in policy.get("topics", ())
                or policy.get("owner_approved") is not True or policy.get("signal_id") != signal_id
                or type(policy.get("version")) is not int or policy["version"] != version
                or not isinstance(policy.get("channel"), str)
                or not re.fullmatch(r"owner:[a-f0-9]{64}", policy["channel"])
                or parse_timestamp(policy.get("valid_until")) <= now):
            return "未授权"
        target = policy["channel"]
        if operation == "approve":
            con.execute("INSERT INTO notice_status(event,channel,state,updated) VALUES(?,?,?,?)",
                        (event, target, "已入队", instant))
            return "已入队"
        if channel != target:
            return "授权目标已改变"
        if policy.get("quiet") is not False:
            return "静默"
        quota = policy.get("daily_limit")
        used = con.execute("SELECT COUNT(*) FROM notice_status WHERE attempt_day=?", (day,)).fetchone()[0]
        if type(quota) is not int or used >= quota:
            return "额度不足"
        # Persist the reservation before observing an outcome. A restart sees
        # this version as claimed, even if no acknowledgement ever arrives.
        con.execute("UPDATE notice_status SET state='派发中',attempt_day=?,updated=? WHERE event=?",
                    (day, instant, event))
        return "本次占用"
    next_state = _TRANSITIONS.get(state, {}).get(operation)
    if not next_state:
        raise ValueError("通知状态转换无效")
    digest = None
    if operation == "receipt":
        if (not isinstance(proof, dict) or proof.get("channel") != channel
                or proof.get("signal_id") != signal_id or type(proof.get("version")) is not int
                or proof["version"] != version
                or proof.get("owner_confirmed") is not True):
            raise ValueError("缺少关联的本人实收证据")
        digest = _identity(normalized_id(proof.get("reference")))
        if con.execute("SELECT 1 FROM notice_status WHERE proof=?", (digest,)).fetchone():
            raise ValueError("该实收证据已绑定其他通知")
    con.execute("UPDATE notice_status SET state=?,updated=?,proof=? WHERE event=?",
                (next_state, instant, digest, event))
    return next_state


def _session_items(con, instant, steps):
    """Local review only. Never resolve an intraday key through a daily send route."""
    latest = {}
    triggers = {}
    items = []
    rollback = False
    if con.execute("SELECT 1 FROM sqlite_master WHERE name='capture_clock'").fetchone():
        seen = con.execute("SELECT seen FROM capture_clock WHERE id=1").fetchone()
        rollback = seen and seen[0] > instant
    for s in signal_chain(con):
        key = s["signal_id"]
        if key in latest:
            latest[key]["state"] = "已撤回" if s["kind"] in ("withdrawal", "risk") else "已被更新"
        if s["known_at"] > instant:
            continue
        expired = s["expired"] or instant >= s["expires_at"]
        state = "已过期" if expired else "暂停待核" if s["kind"] == "review" else "待审核"
        if rollback and not expired:
            state = "暂停待核"
        if s["status"] == "收盘确认" and not expired:
            state = "已复核"
        details = {k: s[k] for k in ("entity_id", "trade_date", "version", "known_at", "expires_at", "reasons", "price")}
        first = s["first"]
        item = dict(details, signal_id=key, intraday=True, kind="盘中重新触发" if s["kind"] == "recovery" else "盘中" + _LABELS[s["kind"]], state=state,
                    change=s["status"], first_price=first["price"], first_at=first["checked_at"],
                    phase=first["phase"], name=first["security"], first_reasons=first["reasons"],
                    invalid_below_cny=first["decision"]["invalid_below_cny"],
                    last_state=None, timings=public_steps(steps.get(s["event"], {}), instant))
        latest[key] = item
        items.append(item)
        if state == "待审核" and s["status"] == "有效":
            triggers[key] = s
    checked = {}
    for key, signal in triggers.items():
        item = latest[key]
        if (item["version"] == signal["version"] and item["state"] == "待审核"
                and not reviewable_origin(con, signal, checked)):
            item.update(state="暂停待核", change="原始证据待核")
    return items
