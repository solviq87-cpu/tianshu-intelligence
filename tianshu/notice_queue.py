"""Enqueue and check signal and subscription records in the caller's transaction."""

import json
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, normalized_id
from .facts import _canonical, _check, _fingerprint, _utc
from .journal import _checked_runs, _header
from .notice_binding import TOPICS, active_binding
from .session_receipt import signal_chain, signals_exist
from .notice_log import _exists as has_steps, _identity, append_step, change_reference, create_steps, traces

_LABELS = {"selection": "首次入选", "risk": "风险变化", "review": "风险待核实",
           "correction": "关联更正", "withdrawal": "关联撤回", "recovery": "风险解除"}
_TABLES = {"notice_events", "notice_jobs", "notice_status"}


def _present(con):
    tables = {name for name, in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name IN ('notice_events','notice_jobs','notice_status')")}
    if tables and tables != _TABLES:
        raise ValueError("通知版本或待审队列缺失")
    return bool(tables)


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
        _check(not signals_exist(con), "盘中信号缺少待审队列")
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
    if _has_topics(con):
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
    check_topics(con)
    return traces(con)


TOPIC_ID = re.compile(r"T[0-9a-f]{32}")


def _has_topics(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE name='notice_topics'").fetchone()


def window_jobs(con, after=None, window=None):
    """Read only new local jobs. The dispatch path verifies every decision again."""
    if not _present(con):
        _check(not after, "自动派发期间待审队列已变化")
        return 0, []
    latest, = con.execute("SELECT coalesce(max(id),0) FROM notice_events").fetchone()
    _check(after is None or latest >= after, "自动派发期间待审记录已回退")
    if after is None or latest == after or not has_steps(con):
        return latest, []
    scope = window["terms"]
    links = """SELECT e.id,s.run_id,s.entity_id FROM notice_events e JOIN signals s ON s.id=e.signal
               JOIN reviews v ON v.signal=s.id WHERE e.id>:after AND v.expired=0
               AND NOT EXISTS(SELECT 1 FROM notice_events n WHERE n.signal=e.signal AND n.version>e.version)"""
    if _has_topics(con):
        links += """ UNION ALL SELECT t.event,t.run_id,t.topic FROM notice_topics t
               WHERE t.event>:after AND t.expired=0 AND t.revision=:revision
               AND NOT EXISTS(SELECT 1 FROM notice_topics n WHERE n.topic=t.topic AND n.version>t.version)"""
    # Prioritise new hard holds. The only possible origins are daily decisions
    # and their subscriptions, never intraday, historical or demo records.
    rows = con.execute("""WITH source AS (""" + links + """)
        SELECT e.id,r.trade_date,s.entity_id,e.version,e.kind FROM source s
        JOIN notice_events e ON e.id=s.id JOIN runs r ON r.id=s.run_id
        JOIN notice_steps q ON q.event=e.id AND q.stage='queued'
        LEFT JOIN notice_status d ON d.event=e.id
        WHERE r.mode='daily' AND r.trade_date=:day AND r.batch_id=:batch_id
          AND q.at>:start AND e.known_at>:start AND d.event IS NULL
        ORDER BY e.kind IN ('risk','withdrawal','correction') DESC,e.id""",
        dict(after=after, start=window["at"], day=scope["day"],
             batch_id=scope["daily"]["batch_id"], revision=scope["revision"]))
    return latest, [(event, (day, entity, version)) for event, day, entity, version, kind in rows
                    if kind in scope["kinds"]]


def _enable(con, instant):
    """One-time upgrade on first actual subscription use, preserving ids and step order."""
    _check(con.in_transaction, "可选通知必须与原记录使用同一事务")
    if _has_topics(con):
        return
    capture_reviews(con, instant)
    check_outbox(con)
    if con.execute("SELECT [notnull] FROM pragma_table_info('notice_events') WHERE name='signal'").fetchone()[0]:
        tables = ["notice_events", "notice_jobs", "notice_status"]
        if con.execute("SELECT 1 FROM sqlite_master WHERE name='notice_steps'").fetchone():
            tables.append("notice_steps")
        for name in tables:
            con.execute(f"ALTER TABLE {name} RENAME TO original_{name}")
        create_queue(con)
        if "notice_steps" in tables:
            create_steps(con)
        for name in tables:
            con.execute(f"INSERT INTO {name} SELECT * FROM original_{name} ORDER BY rowid")
        for name in reversed(tables):
            con.execute(f"DROP TABLE original_{name}")
        _check(not con.execute("PRAGMA foreign_key_check").fetchone(), "通知升级关联检查失败")
        check_outbox(con)
    con.execute("""CREATE TABLE notice_topics(
        event INTEGER PRIMARY KEY REFERENCES notice_events(id), topic TEXT NOT NULL,
        version INTEGER NOT NULL, trade_date TEXT NOT NULL, run_id INTEGER NOT NULL REFERENCES runs(id),
        origin TEXT NOT NULL, expires_at TEXT NOT NULL, expired INTEGER NOT NULL CHECK(expired IN (0,1)),
        revision TEXT NOT NULL, UNIQUE(topic,version), UNIQUE(topic,origin))""")


def _today(now):
    return now.astimezone(CHINA).date().isoformat()


def _preferences(db, now):
    # Unconfigured installations, including read-only demonstrations, have no
    # subscriptions. Never place a binding or an address in a business backup.
    if not (db.parent / "runtime" / (db.name + ".owner-bound")).is_file():
        return None
    binding = active_binding(db, now)
    return binding if binding and binding.get("topics") else None


def _key(kind, day, scope):
    return "T" + _fingerprint([kind, day, scope])[:32]


def _enqueue(con, binding, now, kind, run_id, run, scope, origin, deadline=None):
    mode, day, _, start, end = _header(run)
    now = _utc(now)
    end = min(end, binding["valid_until"], _utc(deadline) if deadline else end)
    if (mode != "daily" or not start <= now < end or kind not in binding["topics"]
            or not all(run.get(k) for k in ("frozen_inputs", "authorization_ref", "authorization_until",
                                             "session_evidence", "benchmark_source"))):
        return
    _enable(con, now)
    topic = _key(kind, day, scope)
    previous = con.execute("""SELECT t.version,e.known_at FROM notice_topics t JOIN notice_events e ON e.id=t.event
                              WHERE t.topic=? ORDER BY t.version DESC LIMIT 1""", (topic,)).fetchone()
    _check(not previous or previous[1] <= now, "可选通知版本时刻回拨")
    version = previous[0] + 1 if previous else 1
    values = (topic, version, day, run_id, origin, end, binding["revision"])
    digest = _fingerprint([kind, now, *values])
    event = _add(con, None, version, kind, digest, now, now)
    con.execute("INSERT INTO notice_topics VALUES(?,?,?,?,?,?,?,0,?)", (event, *values))


def capture_learning(con, db, report, report_id, now):
    binding = _preferences(db, now)
    if not binding or "learning" not in binding["topics"] or not report["outcomes"]["counts"]["mature"]:
        return
    recent = [v for v in report["inputs"] if v["trade_date"] == _today(now) and v["mode"] == "daily"]
    if not recent:
        return
    batch = max(recent, key=lambda x: _utc(x["as_of"]))
    run_id, = con.execute("SELECT id FROM runs WHERE mode='daily' AND trade_date=? AND batch_id=?",
                          (batch["trade_date"], batch["batch_id"])).fetchone()
    run, = _checked_runs(con, run_id)
    _enqueue(con, binding, now, "learning", run_id, run, "daily", report_id, report["authorization"]["valid_until"])


def capture_official(con, db, origin, event, now):
    """Coalesce with the primary linked risk notification on the same source revision."""
    if (event["kind"] != "official" or _today(parse_timestamp(event["published_at"])) != _today(now)
            or event["impact"] == "unknown" and event["action"] != "withdraw"):
        return
    binding = _preferences(db, now)
    if not binding or "official" not in binding["topics"]:
        return
    result = con.execute("""SELECT s.id,s.signal_id,s.run_id,e.root_id,e.digest,e.authorization,root.record
        FROM signals s JOIN news_events e ON e.mode=s.mode AND e.signal_id=? AND e.event_id=?
        JOIN news_events root ON root.mode=e.mode AND root.signal_id=e.signal_id AND root.event_id=e.root_id
        WHERE s.mode='daily' AND s.trade_date=? AND s.entity_id=?""",
        (origin, event["event_id"], _today(now), event["entity_id"])).fetchone()
    if not result:
        return
    ident, signal, run_id, root, digest, rights, first = result
    if event["importance"] != "major" and json.loads(first)["importance"] != "major":
        return
    capture_reviews(con, now)
    primary = _identity(change_reference(signal, origin, event))
    if con.execute("""SELECT 1 FROM notice_events WHERE signal=? AND digest=? AND kind<>'review'""",
                   (ident, primary)).fetchone():
        return
    run, = _checked_runs(con, run_id)
    _enqueue(con, binding, now, "official", run_id, run, [origin, root], digest, json.loads(rights)["valid_until"])


def check_topics(con):
    """Check both directions of the optional link. Signal-only archives remain valid."""
    exists = _has_topics(con)
    if not exists:
        _check(not con.execute("SELECT 1 FROM notice_events WHERE signal IS NULL").fetchone(), "通知来源缺失")
        return
    extra = bool(signals_exist(con))
    join = " LEFT JOIN session_signals a ON a.event=e.id" if extra else ""
    count = "(e.signal IS NOT NULL)+(t.event IS NOT NULL)" + ("+(a.event IS NOT NULL)" if extra else "")
    _check(not con.execute("SELECT 1 FROM notice_events e LEFT JOIN notice_topics t ON e.id=t.event"
                           + join + " WHERE " + count + "<>1 LIMIT 1").fetchone(),
           "通知必须且只能关联一个业务来源")
    if extra:
        for _ in signal_chain(con, verify=True):
            pass
    last = {}
    for row in con.execute("""SELECT t.*,e.version,e.kind,e.known_at,e.digest,j.target,r.mode,r.trade_date,r.as_of
           FROM notice_topics t LEFT JOIN notice_events e ON e.id=t.event
           LEFT JOIN notice_jobs j ON j.event=e.id LEFT JOIN runs r ON r.id=t.run_id ORDER BY t.event"""):
        event, key, v, day, batch, origin, end, expired, revision, version, kind, at, digest, recipient, mode, d, start = row
        seq, prior = last.get(key, (0, start))
        _check(mode == "daily" and day == d and kind in TOPICS and recipient == "owner"
               and TOPIC_ID.fullmatch(key) and v == version == seq + 1 and expired in (0, 1)
               and prior <= at == _utc(at) < end == _utc(end) and _today(parse_timestamp(at)) == d
               and re.fullmatch("[a-f0-9]{64}", revision)
               and digest == _fingerprint([kind, at, key, v, day, batch, origin, end, revision]),
               "可选通知的原件、时点或版本不一致")
        if kind == "official":
            linked = con.execute("""SELECT 1 FROM news_events e JOIN signals a ON e.signal_id=a.signal_id
                    AND e.mode=a.mode JOIN signals b ON b.entity_id=a.entity_id AND b.mode=a.mode
                    WHERE e.digest=? AND b.run_id=? AND e.imported_at=?""", (origin, batch, at)).fetchone()
        elif kind == "learning":
            linked = con.execute("""SELECT 1 FROM study_reports WHERE id=? AND mode='daily'
                                     AND recorded_at=?""", (origin, at)).fetchone()
        else:
            linked = con.execute("SELECT 1 FROM close_reviews WHERE run_id=? AND digest=?", (batch, origin)).fetchone()
        _check(linked, "可选通知缺少对应的原始事实")
        last[key] = v, at


def record_session(con, now, *, day, batch, entity, key, prior, kind, until, details):
    """Use the same logical owner, event, step and job as daily notices. Review only."""
    _check(con.in_transaction, "盘中判断与待审任务须在原写入事务内")
    at, end = _utc(now), _utc(until)
    _check((not prior and kind == "selection" and at < end)
           or (prior and prior["signal_id"] == key and prior["known_at"] <= at
               and prior["batch_id"] == batch and kind != "selection"), "盘中变更与原判不符")
    if not signals_exist(con):
        _enable(con, at)
        con.execute("""CREATE TABLE session_signals(
             event INTEGER PRIMARY KEY REFERENCES notice_events(id), signal_id TEXT NOT NULL,
             version INTEGER NOT NULL, trade_date TEXT NOT NULL, batch_id TEXT NOT NULL, entity_id TEXT NOT NULL,
             expires_at TEXT NOT NULL, expired INTEGER NOT NULL CHECK(expired IN (0,1)), frozen TEXT NOT NULL,
             cap TEXT NOT NULL CHECK(cap<=expires_at), cap_proof TEXT NOT NULL, UNIQUE(signal_id,version))""")
    version = prior["version"] + 1 if prior else 1
    raw = _canonical(details)
    identity = key, version, day, batch, entity, end
    digest = _fingerprint([prior and prior["digest"], *identity, kind, at, raw])
    event = _add(con, None, version, kind, digest, at, at)
    con.execute("INSERT INTO session_signals VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (event, *identity, int(end <= at), raw, end, _fingerprint([digest, end])))


def restrict_session(con, prior, now, end):
    """A revised authorization or clock may shorten an existing review, never renew it."""
    cap = _utc(end)
    if cap < prior["expires_at"]:
        con.execute("""UPDATE session_signals SET cap=?,cap_proof=?,expired=max(expired,?)
                       WHERE event=? AND cap>?""",
                    (cap, _fingerprint([prior["digest"], cap]), int(cap <= _utc(now)), prior["event"], cap))


def revise_session(con, now, prior, kind, origin, status, reasons, *, price=None, until=None, **extra):
    first = prior["first"]
    details = dict(first=first, origin=origin, status=status, reasons=reasons, price=price, **extra)
    end = min(_utc(until or first["authorized_until"]), first["authorized_until"])
    record_session(con, now, day=prior["trade_date"], batch=prior["batch_id"], entity=prior["entity_id"],
                   key=prior["signal_id"], prior=prior, kind=kind, until=end, details=details)


def session_hold(con, now, entity, hold, digest, permission):
    """An official hold suspends pending opportunities immediately, even between ticks."""
    if not signals_exist(con):
        return
    day = now.astimezone(CHINA).date().isoformat()
    latest = {s["signal_id"]: s for s in signal_chain(con, day) if s["entity_id"] == entity}
    for prior in latest.values():
        if prior["status"] in ("风险撤回", "收盘撤回") or (prior["kind"] == "review" and hold != "block"):
            continue
        hard = hold == "block"
        # Pending news must not downgrade an observed withdrawal. Append
        # the review without carrying a price reset into a later clearance.
        status = "已撤回" if prior["status"] == "已撤回" else "暂停待核"
        revise_session(con, now, prior, "risk" if hard else "review", {"news": digest},
                       "风险撤回" if hard else status, ["公告硬风险" if hard else "公告待核"],
                       until=permission)
