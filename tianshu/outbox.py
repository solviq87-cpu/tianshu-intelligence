"""Owner-only local review ledger. This module never contacts a provider."""

from hashlib import sha256
import json
from math import ceil
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, normalized_id
from .archive import _checked_runs, _transaction, _utc
from .events import change_reference, check_events, event_holds
from .notice_log import _exists as has_steps, append_step, traces, public_steps
from .notice_binding import TOPICS, action_id, active_binding, claimed_actions
from . import notice_topics

_LABELS = {"selection": "首次入选", "risk": "风险变化", "review": "风险待核实",
           "correction": "关联更正", "withdrawal": "关联撤回", "recovery": "风险解除"}
_TABLES = {"notice_events", "notice_jobs", "notice_status"}
_TRANSITIONS = {"派发中": {"accepted": "网关受理", "failed": "失败", "unknown": "状态未知"},
                "网关受理": {"receipt": "实收证据已核", "failed": "失败", "unknown": "状态未知"},
                "状态未知": {"receipt": "实收证据已核", "accepted": "网关受理", "failed": "失败"}}


def _present(con):
    tables = {name for name, in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('notice_events','notice_jobs','notice_status')")}
    if tables and tables != _TABLES:
        raise ValueError("通知版本或待审队列缺失")
    return bool(tables)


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
    if has_steps(con):
        query += " AND NOT EXISTS (SELECT 1 FROM notice_steps t WHERE t.event=e.id AND t.stage='expired')"
    for event, key, digest, known in con.execute(query, (instant,)).fetchall():
        origin = linked_change(con, key, digest, known)
        if origin and origin["valid_until"] <= instant:
            append_step(con, event, "expired", instant, {"expires_at": origin["valid_until"]})
        elif origin and deadlines is not None:
            # Reuse the verified link. This deadline concerns the notification,
            # never the eligibility of the underlying daily decision.
            deadlines[key] = parse_timestamp(origin["valid_until"])


def _add(con, signal, version, kind, digest, known, queued_at=None):
    event = con.execute(
        "INSERT INTO notice_events(signal,version,kind,digest,known_at) VALUES(?,?,?,?,?)",
        (signal, version, kind, digest, known)).lastrowid
    # Logical owner only. No provider, address or assumed permission.
    con.execute("INSERT INTO notice_jobs(event,target) VALUES(?, 'owner')", (event,))
    if queued_at is not None:
        append_step(con, event, "queued", queued_at, {})
    return event


def create_queue(con):
    con.execute("""CREATE TABLE notice_events(
        id INTEGER PRIMARY KEY, signal INTEGER REFERENCES signals(id),
        version INTEGER NOT NULL CHECK(version>=1), kind TEXT NOT NULL,
        digest TEXT NOT NULL, known_at TEXT NOT NULL,
        UNIQUE(signal,version), UNIQUE(signal,digest))""")
    con.execute("""CREATE TABLE notice_jobs(
        event INTEGER PRIMARY KEY REFERENCES notice_events(id),
        target TEXT NOT NULL CHECK(target='owner'))""")
    con.execute("""CREATE TABLE notice_status(
        event INTEGER PRIMARY KEY REFERENCES notice_events(id), channel TEXT NOT NULL,
        state TEXT NOT NULL, updated TEXT NOT NULL, attempt_day TEXT, proof TEXT UNIQUE)""")


def capture_reviews(con, instant, run_id=None):
    """Call after inserting this run's review rows, before committing archive.save."""
    if not con.in_transaction:
        raise ValueError("待审入队须与信号留档使用同一事务")
    inserted = run_id
    if not _present(con):
        # A pre-extension database already has durable reviews. Import their
        # original decision times without changing any persisted expiry state.
        create_queue(con)
        run_id = None
    elif run_id is None:
        return
    query = """SELECT s.id,s.signal_id,r.as_of,s.run_id FROM signals s
        JOIN reviews v ON v.signal=s.id JOIN runs r ON r.id=s.run_id
        WHERE s.mode='daily' AND r.mode='daily'"""
    params = ()
    if run_id is not None:
        query += " AND r.id=?"
        params = (run_id,)
    for signal, key, at, original in con.execute(query, params):
        if at > _utc(instant) and run_id is not None:
            raise ValueError("不能提前创建待审通知")
        _add(con, signal, 1, "selection", _identity(key), at, instant if inserted == original else None)


def record_change(con, signal_id, kind, event_ref, known_at, now):
    """Hook for an already validated, material change in the same SQL transaction.

    Each version retains the original signal, including withdrawals/corrections.
    Incomplete reviews suppress the opportunity but do not generate a new alert.
    """
    if kind not in _LABELS or kind == "selection":
        raise ValueError("通知变更类型无效")
    normalized_id(event_ref)
    capture_reviews(con, now)
    row = con.execute("""SELECT s.id,v.expired,v.expires_at,r.as_of
        FROM signals s JOIN reviews v ON v.signal=s.id JOIN runs r ON r.id=s.run_id
        WHERE s.signal_id=? AND s.mode='daily' AND r.mode='daily'""", (signal_id,)).fetchone()
    if not row:
        return None
    signal, expired, end, start = row
    known = _utc(parse_timestamp(known_at) if isinstance(known_at, str) else known_at)
    instant = _utc(now)
    digest = _identity(event_ref)
    prior = con.execute("SELECT version,kind FROM notice_events WHERE signal=? AND digest=?",
                        (signal, digest)).fetchone()
    if prior:
        if prior[1] != kind:
            raise ValueError("同一风险版本的通知类型冲突")
        return prior[0]
    if expired or instant >= end:
        return None
    last = con.execute("""SELECT version,known_at FROM notice_events
                          WHERE signal=? ORDER BY version DESC LIMIT 1""", (signal,)).fetchone()
    if not last or not start <= last[1] <= known <= instant:
        raise ValueError("通知变更早于上一状态或晚于当前时刻")
    version = last[0] + 1
    _add(con, signal, version, kind, digest, known, instant)
    return version


def _entries(con):
    return con.execute("""SELECT s.id,s.signal_id,s.entity_id,s.trade_date,r.as_of,v.expires_at,v.expired,
                                 e.id,e.version,e.kind,e.digest,e.known_at,j.target
        FROM reviews v JOIN signals s ON s.id=v.signal JOIN runs r ON r.id=s.run_id
        LEFT JOIN notice_events e ON e.signal=v.signal LEFT JOIN notice_jobs j ON j.event=e.id
        ORDER BY s.id,e.version""")


def check_outbox(con):
    """Validate any extension on the candidate backup. Legacy reviews remain valid."""
    if not _present(con):
        return
    if con.execute("""SELECT 1 FROM notice_events e LEFT JOIN reviews v ON v.signal=e.signal
                      WHERE e.signal IS NOT NULL AND v.signal IS NULL LIMIT 1""").fetchone():
        raise ValueError("通知缺少关联待审记录")
    last = {}
    for signal, key, _, _, start, end, _, _, version, kind, digest, known, target in _entries(con):
        old_version, old_at = last.get(signal, (0, start))
        if (target != "owner" or version != old_version + 1 or kind not in _LABELS
                or not isinstance(digest, str) or not re.fullmatch("[0-9a-f]{64}", digest)
                or not isinstance(known, str) or _utc(known) != known or not old_at <= known < end
                or (version == 1 and (kind != "selection" or digest != _identity(key) or known != start))
                or (version > 1 and kind == "selection")):
            raise ValueError("通知与原信号、版本或待审记录不一致")
        last[signal] = version, known
    states = {"已入队", "派发中", "网关受理", "状态未知", "失败", "实收证据已核"}
    query = """SELECT d.state,d.channel,d.updated,d.attempt_day,d.proof,e.known_at,r.expires_at,s.trade_date
            FROM notice_status d JOIN notice_events e ON d.event=e.id
            JOIN signals s ON e.signal=s.id JOIN reviews r ON s.id=r.signal"""
    if notice_topics._exists(con):
        query += """ UNION ALL SELECT d.state,d.channel,d.updated,d.attempt_day,d.proof,e.known_at,
                        t.expires_at,t.trade_date FROM notice_status d JOIN notice_events e ON d.event=e.id
                        JOIN notice_topics t ON t.event=e.id"""
    for state, channel, stamp, day, proof, start, end, trade_day in con.execute(query):
        if (state not in states or not re.fullmatch("owner:[a-f0-9]{64}", channel)
                or _utc(stamp) != stamp or stamp < start
                or (state == "已入队" and (day is not None or stamp >= end))
                or (state != "已入队" and day != trade_day)
                or (proof is not None) != (state == "实收证据已核")
                or proof is not None and not re.fullmatch("[a-f0-9]{64}", proof)):
            raise ValueError("通知占用、回执或设备关联有误")
    notice_topics.check_topics(con)
    return traces(con)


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
        result.update(enabled=True, reason="已绑定本人私聊，仍需终端逐条确认")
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
            item = dict(signal_id=key, entity_id=entity, trade_date=day, version=version,
                        known_at=known, expires_at=end, kind=_LABELS[kind], state=state,
                        last_state=last if last and updated <= instant else None,
                        timings=public_steps(steps.get(event, {}), instant))
            if origin:
                item["origin"] = origin
            latest[signal] = item
            result["items"].append(item)
        result["items"].extend(notice_topics.public_items(con, instant, binding, holds, claims, steps, legacy))
        result["items"].sort(key=lambda r: (r["known_at"], r["version"]), reverse=True)
        # Daily signals and their revisions already refresh with the stock view.
        # Only this page needs the local binding and optional subscription cutoffs.
        due = [r["expires_at"] for r in result["items"] if "topic_id" in r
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
