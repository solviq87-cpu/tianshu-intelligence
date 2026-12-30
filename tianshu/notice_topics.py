"""Optional owner summaries. A source link, never a synthetic stock or signal.

Sources and jobs commit together. The only transport, quota, owner confirmation,
claim history and receipt chain are the existing single-notification path.
"""

import json

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, STOCK
from .journal import _checked_runs, _utc
from .events import event_holds
from .notice_binding import TOPICS, action_id
from .notice_queue import (TOPIC_ID, _enqueue, _has_topics as _exists, _key, _preferences,
                           _today, capture_learning, capture_official, check_topics)
from .facts import _check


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
