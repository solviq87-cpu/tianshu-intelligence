"""Optional owner summaries. A source link, never a synthetic stock or signal.

Sources and jobs commit together. The only transport, quota, owner confirmation,
claim history and receipt chain are the existing single-notification path.
"""

import json
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, STOCK
from .archive import _checked_runs, _header, _utc
from .events import event_holds
from .notice_binding import TOPICS, action_id, active_binding
from .pipeline import _check, _fingerprint


TOPIC_ID = re.compile(r"T[0-9a-f]{32}")


def _exists(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE name='notice_topics'").fetchone()


def _enable(con, instant):
    """One-time upgrade on first actual subscription use, preserving ids and step order."""
    from .outbox import capture_reviews, check_outbox, create_queue
    from .notice_log import create_steps
    _check(con.in_transaction, "可选通知必须与原记录使用同一事务")
    if _exists(con):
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
    from .outbox import _add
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


def capture_close(con, db, run_id, now):
    binding = _preferences(db, now)
    if not binding or not {"closing", "plan"}.intersection(binding["topics"]):
        return
    row = con.execute("SELECT frozen,digest FROM close_reviews WHERE run_id=?", (run_id,)).fetchone()
    if not row or not row[0]:
        return
    review = json.loads(row[0])
    if review["state"] != "已冻结" or review["trade_date"] != _today(now):
        return
    run, = _checked_runs(con, run_id)
    _enqueue(con, binding, now, "closing", run_id, run, run["batch_id"], row[1])
    holds = event_holds(con, now)
    candidates = [r["signal_id"] for r in review["rows"] if r["candidate"]]
    if review["next_date"] and candidates and not any(s in holds for s in candidates):
        _enqueue(con, binding, now, "plan", run_id, run, run["batch_id"], row[1])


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
    from .outbox import _identity, capture_reviews
    from .events import change_reference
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
    exists = _exists(con)
    if not exists:
        _check(not con.execute("SELECT 1 FROM notice_events WHERE signal IS NULL").fetchone(), "通知来源缺失")
        return
    _check(not con.execute("""SELECT 1 FROM notice_events e LEFT JOIN notice_topics t ON e.id=t.event
          WHERE (e.signal IS NULL)=(t.event IS NULL) LIMIT 1""").fetchone(), "通知必须且只能关联一个业务来源")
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


def find(con, selection):
    if not _exists(con):
        return None
    return con.execute("""SELECT t.run_id,t.topic,e.id,e.kind,e.digest,e.known_at,t.expires_at,t.expired,
        (SELECT max(version) FROM notice_topics WHERE topic=t.topic),s.state,s.channel
        FROM notice_topics t JOIN notice_events e ON t.event=e.id LEFT JOIN notice_status s ON s.event=t.event
        WHERE t.trade_date=? AND t.topic=? AND t.version=?""", selection).fetchone()


def transition_row(con, key, version):
    if not _exists(con):
        return None
    return con.execute("""SELECT e.id,e.kind,e.known_at,t.expires_at,t.expired,
             (SELECT MAX(version) FROM notice_topics WHERE topic=t.topic),t.trade_date
        FROM notice_topics t JOIN notice_events e ON e.id=t.event JOIN notice_jobs j ON e.id=j.event
        WHERE t.topic=? AND e.version=? AND j.target='owner'""", (key, version)).fetchone()


def _live(con, kind, origin, run_id, holds):
    if kind == "official":
        return not con.execute("""SELECT 1 FROM news_events e JOIN news_events n ON e.mode=n.mode
            AND n.signal_id=e.signal_id AND n.previous_id=e.event_id WHERE e.digest=?""", (origin,)).fetchone()
    if kind == "plan":
        raw, = con.execute("SELECT frozen FROM close_reviews WHERE run_id=?", (run_id,)).fetchone()
        plan = json.loads(raw)
        candidates = {r["signal_id"] for r in plan["rows"] if r["candidate"]}
        if candidates.intersection(holds):
            return False
        # A later release requires a fresh assessment. It must not revalidate
        # an earlier approval to forward the plan that preceded the hold.
        return not any(key in candidates for key, in con.execute("""
            SELECT s.signal_id FROM notice_events e JOIN signals s ON e.signal=s.id
            WHERE s.run_id=? AND e.version>1""", (run_id,)))
    if kind == "learning":
        return not con.execute("""SELECT 1 FROM study_reports old JOIN study_reports latest ON old.mode=latest.mode
            WHERE old.id=? AND latest.rowid>old.rowid""", (origin,)).fetchone()
    return True


def public_items(con, instant, binding, holds, claims, steps, legacy):
    from .notice_log import public_steps
    if not _exists(con):
        return
    for row in con.execute("""SELECT t.*,r.batch_id,e.kind,e.known_at,d.state,d.updated,
            (SELECT max(version) FROM notice_topics WHERE topic=t.topic)
            FROM notice_topics t JOIN notice_events e ON e.id=t.event
            JOIN runs r ON r.id=t.run_id
            LEFT JOIN notice_status d ON d.event=e.id WHERE e.known_at<=?""", (instant,)):
        event, key, version, day, run_id, origin, end, expired, revision, batch, kind, known, last, stamp, latest = row
        if last and last != "已入队":
            state = last if stamp <= instant else "暂停待核"
        elif action_id(key, version) in claims:
            state = "已占用，结果待核"
        elif expired or instant >= end:
            state = "已过期"
        elif version != latest or not _live(con, kind, origin, run_id, holds):
            state = "已被更新"
        elif (day, batch) in legacy:
            state = "许可期限待核"
        elif not binding or revision != binding["revision"] or kind not in binding.get("topics", ()):
            state = "订阅失效"
        else:
            state = last or "待审核"
        item = dict(topic_id=key, topic=kind, trade_date=day, version=version, known_at=known, expires_at=end,
                    kind=TOPICS[kind], state=state, last_state=last if last and stamp <= instant else None,
                    timings=public_steps(steps.get(event, {}), instant))
        if kind == "official":
            signal, root, doc, raw = con.execute("""SELECT signal_id,root_id,event_id,record
                                                    FROM news_events WHERE digest=?""", (origin,)).fetchone()
            item.update(entity_id=json.loads(raw)["entity_id"],
                        origin=dict(signal_id=signal, root_id=root, event_id=doc))
        elif kind == "learning":
            item["report_id"] = origin
        else:
            item["batch_id"] = batch
        yield item


def _announcement(con, origin, run, known):
    from .events import _validate
    signal, root, raw, auth = con.execute("""SELECT signal_id,root_id,record,authorization FROM news_events
                                          WHERE digest=? AND mode='daily'""", (origin,)).fetchone()
    event, permit = json.loads(raw), json.loads(auth)
    _validate(event, permit, parse_timestamp(known))
    day = run["trade_date"]
    published = parse_timestamp(event["published_at"])
    entity = event["entity_id"]
    _check(event["kind"] == "official" and _today(published) == day and STOCK.fullmatch(entity)
           and any(row["entity_id"] == entity for row in run["rows"]), "公告不属于该日当时的正式证券")
    change = {"publish": "发布", "withdraw": "撤回", "correct": "更正", "resolve": "解除"}[event["action"]]
    risk = {"risk": "已确认风险", "unknown": "影响待核实", "catalyst": "影响须另行核实",
            "resolved": "该事项已解除，其他风险须另核"}[event["impact"]]
    text = (f"{entity[:2]} {entity[-6:]} · 官方原文{change} · 发布时间 {published.astimezone(CHINA):%H:%M:%S}\n"
            f"{risk}。请在本机查看原文和更正链。")
    return text, _utc(published), [signal, root]


def _learning(con, origin, run):
    from .study import _read, conflicting_report
    stored = con.execute("""SELECT id,mode,recorded_at,frozen,digest FROM study_reports WHERE id=?""",
                         (origin,)).fetchone()
    report = _read(con, stored)
    _check(not conflicting_report(report), "研究日历休市日与冻结交易日冲突，暂停转发")
    stats = report["outcomes"]["counts"]
    _check(stored[1] == "daily" and stats["mature"] and any(
           r["trade_date"] == run["trade_date"] and r["batch_id"] == run["batch_id"]
           for r in report["inputs"]), "学习日报无当日正式来源或已成熟标签")
    text = (f"本机学习日报 · 已成熟 {stats['mature']} 条，待成熟 {stats['pending']} 条，"
            f"未知 {stats['unknown']} 条。\n仅汇总标签进度。本报告未改变正式权重。")
    return text, _utc(run["as_of"]), "daily"


def _closing(con, kind, run, run_id, known):
    from .review import _records
    (_, frozen), = _records(con, run_id)
    day, batch = run["trade_date"], run["batch_id"]
    c = frozen["coverage"]
    _check(frozen["trade_date"] == day and frozen["batch_id"] == batch and frozen["state"] == "已冻结"
           and frozen["captured_at"] == known and c["total"] == len(run["rows"]), "收盘复盘与原判不符")
    if kind == "closing":
        text = (f"本机收盘留档 · 本批 {c['total']} 只，原判入选 {c['eligible']} 只，风险拦截 {c['blocked']} 只，"
                f"风险缺证 {c['risks_missing']} 只。\n仅汇总当时记录，后续风险另核。")
    else:
        next_date = frozen["next_date"]
        _check(next_date and next_date == run["next_session"]["trade_date"] and next_date > day
               and 0 < c["candidates"] == sum(r["candidate"] for r in frozen["rows"]),
               "次日观察缺少已核交易日或原始资格")
        text = (f"本机收盘计划 · {next_date} 有 {c['candidates']} 只待复核。\n"
                "请届时重核交易资格、行情和风险。不含次日价格或交易指令。")
    return text, _utc(run["as_of"]), batch


def content(con, run, run_id, event, key, kind, known, policy, now):
    origin, revision = con.execute("SELECT origin,revision FROM notice_topics WHERE event=?", (event,)).fetchone()
    _check(kind in policy["topics"] and revision == policy["revision"], "未订阅此项或原授权已撤销")
    _check(_live(con, kind, origin, run_id, event_holds(con, now)), "原通知已变更或存在后续风险")
    if kind == "official":
        text, source, scope = _announcement(con, origin, run, known)
    elif kind == "learning":
        text, source, scope = _learning(con, origin, run)
    else:
        text, source, scope = _closing(con, kind, run, run_id, known)
    _check(key == _key(kind, run["trade_date"], scope) and source <= known, "订阅来源与当时记录不符")
    return text, source
