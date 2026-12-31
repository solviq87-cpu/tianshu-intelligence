"""Append-only local research governance. Never writes production weights or signals."""

from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .journal import _transaction, _utc
from .study import _read as read_study, reproduce_study
from .facts import _canonical, _check, _fingerprint, _scheduled_closure

FORWARD_DAYS = 60
_ACTIONS = {"shadow_approve": "已批准", "shadow_reject": "已拒绝", "shadow_rollback": "已回退"}


def _schema(con):
    con.execute("""CREATE TABLE IF NOT EXISTS shadow_events(
        seq INTEGER PRIMARY KEY, at TEXT NOT NULL, kind TEXT NOT NULL, candidate TEXT NOT NULL,
        study TEXT REFERENCES study_reports(id), run_id INTEGER REFERENCES runs(id),
        payload TEXT NOT NULL, digest TEXT NOT NULL UNIQUE)""")
    con.execute("""CREATE TABLE IF NOT EXISTS shadow_head(
        slot INTEGER PRIMARY KEY CHECK(slot=1), digest TEXT NOT NULL)""")
    con.execute("INSERT OR IGNORE INTO shadow_head VALUES(1,'')")


def _exists(con):
    count, = con.execute("""SELECT count(*) FROM sqlite_master WHERE type='table'
                            AND name IN ('shadow_events','shadow_head')""").fetchone()
    _check(count != 1, "影子记录或末次摘要缺失")
    return count == 2


def _study(con, key, instant):
    entry = con.execute("SELECT mode,recorded_at,frozen,digest FROM study_reports WHERE id=?", (key,)).fetchone()
    _check(entry, "找不到学习报告")
    mode, recorded, frozen, digest = entry
    report = read_study(con, (key, mode, recorded, frozen, digest))
    recorded = _utc(recorded)
    _check(mode in ("daily", "historical") and recorded <= instant, "报告摘要、用途或记录时间不符")
    cutoff = parse_timestamp(recorded)
    _check(report["spec"]["end_date"] <= cutoff.astimezone(CHINA).date().isoformat()
           and report["inputs"] and report["outcomes"]["rows"], "报告缺少已结束的研究区间")
    for batch in report["inputs"]:
        decision = parse_timestamp(batch["as_of"])
        _check(batch["mode"] == mode and decision <= cutoff
               and decision.astimezone(CHINA).date().isoformat() == batch["trade_date"],
               "报告引用了异用途或未来输入")
    for row in report["outcomes"]["rows"]:
        known = parse_timestamp(row["known_at"])
        _check(row["mode"] == mode and parse_timestamp(row["as_of"]) <= known <= cutoff,
               "后验来自异用途或未来")
        if row["state"] == "mature":
            _check(known >= datetime.combine(date.fromisoformat(row["exit_date"]), time(15), CHINA),
                   "后验早于实际成熟时刻")
    return report, recorded


def _factor(report, group, name, horizon):
    matches = [f for f in report["evaluation"]["factors"]
               if (f["group"], f["name"], f["horizon"]) == (group, name, horizon)]
    _check(type(horizon) is int and horizon > 0 and len(matches) == 1, "须唯一指定已冻结的因子及持有期")
    return matches[0]


def _issues(report, factor):
    problems = []
    if (factor["state"] != "可比较" or factor["failures"]
            or factor["valid_folds"] < report["spec"]["evaluation"]["min_folds"]):
        problems.append("可比窗口不足或存在失败组")
    for key, reason in (("gain_pct", "未证明独立净增益"), ("stress_gain_pct", "未证明压力成本下净增益")):
        value = factor[key]
        if value is None or not Decimal(value).is_finite() or Decimal(value) <= 0:
            problems.append(reason)
    return problems


def _stability(factor):
    return {k: factor[k] for k in ("gain_pct", "stress_gain_pct", "min_gain_pct", "max_gain_pct",
                                    "valid_folds", "positive_folds")}


def _append(con, head, instant, kind, candidate, data, *, study=None, run_id=None):
    fields = [instant, kind, candidate, study, run_id, _canonical(data)]
    digest = _fingerprint([head, *fields])
    con.execute("""INSERT INTO shadow_events(at,kind,candidate,study,run_id,payload,digest)
                   VALUES(?,?,?,?,?,?,?)""", (*fields, digest))
    _check(con.execute("UPDATE shadow_head SET digest=? WHERE slot=1 AND digest=?",
                       (digest, head)).rowcount == 1, "影子版本已变更")
    return digest


def _view(item, active):
    summary = {}
    for batch in item["batches"]:
        day = batch["trade_date"]
        counts = summary.setdefault(day, dict(trade_date=day, total=0, eligible=0, hits=0, unknown=0))
        for row in batch["rows"]:
            counts["total"] += 1
            counts["eligible"] += row["status"] == "eligible"
            counts["hits"] += row["hit"] is True
            counts["unknown"] += row["hit"] is None
    dates = sorted(summary)
    verified = item.get("verified", {})
    days = verified.get("days", 0)
    failures = list(item["issues"]) + verified.get("issues", [])
    if days < FORWARD_DAYS:
        failures.append("未完成 60 个实际交易日的独立前向复验")
    if verified and len(dates) > days + item["horizon"]:
        failures.append("已有后续成熟窗口，须先更新复验")
    ready = not failures and item["state"] == "观察中"
    return dict(candidate_id=item["id"], report_id=item["report"], version=item["version"],
                group=item["group"], name=item["name"], horizon=item["horizon"],
                created_at=item["created_at"], state="待审批" if ready else item["state"],
                observations=[summary[d] for d in dates],
                days=len(dates), first_date=dates[0] if dates else None, last_date=dates[-1] if dates else None,
                verification_id=verified.get("report"), verified_days=days, ready=ready, failures=failures,
                active=active == item["id"], previous=item.get("previous"), decisions=item["decisions"],
                forward_gain_pct=verified.get("gain_pct"), forward_stress_gain_pct=verified.get("stress_gain_pct"),
                initial=item["initial"], forward=verified.get("stability"))


def _target(item, action, active, head):
    _check(action in _ACTIONS, "未知的影子审批动作")
    if action == "shadow_approve":
        _check(_view(item, active)["ready"], "未完成独立前向复验或收益、稳定性证据不足")
    elif action == "shadow_rollback":
        _check(active == item["id"] and item["state"] == "已批准", "仅可回退当前批准的版本")
    else:
        _check(item["state"] == "观察中", "候选已作决定")
    return _fingerprint(["shadow", action, item["id"], head, active, item.get("previous")])


def _book(con, instant=None):
    """Verify the event chain including the final event and every linked source."""
    items, active, head, clock = {}, None, "", ""
    if not _exists(con):
        return items, active, head
    for at, kind, key, study, run_id, payload, digest in con.execute(
            "SELECT at,kind,candidate,study,run_id,payload,digest FROM shadow_events ORDER BY seq"):
        _check(clock <= at and (instant is None or at <= instant)
               and digest == _fingerprint([head, at, kind, key, study, run_id, payload]),
               "影子历史已变更或时钟回拨")
        data = json.loads(payload)
        if study:
            _, recorded = _study(con, study, at)
            _check(recorded == data["recorded"], "报告记录时间已变更")
        if kind == "propose":
            _check(key not in items, "重复候选")
            items[key] = dict(data, id=key, report=study, created_at=at, state="观察中", batches=[], decisions=[])
        elif kind == "capture":
            frozen, = con.execute("SELECT frozen FROM runs WHERE id=?", (run_id,)).fetchone()
            _check(data["original"] == _fingerprint(frozen), "影子输入与原决策不一致")
            items[key]["batches"].append(dict(data, at=at, run_id=run_id))
        elif kind == "verify":
            items[key]["verified"] = dict(data, report=study)
        else:
            item = items[key]
            _check(_target(item, kind, active, head) == data["target"], "审批目标与版本链不符")
            item["state"] = _ACTIONS[kind]
            item["decisions"].append(dict(action=kind, at=at))
            if kind == "shadow_approve":
                item["previous"], active = active, key
            elif kind == "shadow_rollback":
                active = item["previous"]
        clock, head = at, digest
    _check(con.execute("SELECT digest FROM shadow_head WHERE slot=1").fetchone() == (head,),
           "影子审批记录缺失")
    if con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='shadow_gaps'").fetchone():
        for gap, in con.execute("SELECT at FROM shadow_gaps"):
            for item in items.values():
                if item["state"] == "观察中" and item["created_at"] <= gap:
                    item["issues"] = list(dict.fromkeys(item["issues"] + [
                        "独立观察曾中断，不能事后补计或批准此批候选"]))
    return items, active, head


def capture_isolated(con, run_id, run, instant):
    """A failed candidate cannot discard a valid new daily decision or gain forward credit."""
    if run["mode"] != "daily":
        return
    con.execute("SAVEPOINT shadow_capture")
    try:
        capture_shadow(con, run_id, run, instant)
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, RecursionError):
        con.execute("ROLLBACK TO shadow_capture")
        con.execute("""CREATE TABLE IF NOT EXISTS shadow_gaps(
            run_id INTEGER PRIMARY KEY REFERENCES runs(id), at TEXT NOT NULL)""")
        con.execute("INSERT INTO shadow_gaps VALUES(?,?)", (run_id, instant))
    con.execute("RELEASE shadow_capture")


def check_shadows(con):
    _book(con)


def propose_shadow(db, report_id, group, name, horizon, now):
    with _transaction(db, now) as (con, instant):
        _schema(con)
        items, _, head = _book(con, instant)
        report, recorded = _study(con, report_id, instant)
        reproduce_study(con, report, recorded)
        factor = _factor(report, group, name, horizon)
        _check(factor["observed"] > 0 and report["spec"]["evaluation"]["baseline"] == "eligible",
               "缺少原因子证据或原入选对照")
        key = _fingerprint([report_id, factor["version"], group, name, horizon])
        if key not in items:
            data = dict(group=group, name=name, horizon=horizon, version=factor["version"], recorded=recorded,
                        initial=_stability(factor), issues=["原研究" + reason for reason in _issues(report, factor)])
            _append(con, head, instant, "propose", key, data, study=report_id)
        return key


def _signal(row, item):
    source = "rules" if item["group"] == "原规则" else "patterns"
    facts = [f for f in row.get(source, []) if f["name"] == item["name"]
             and (source == "rules" or f["group"] == item["group"])]
    hit = facts[0]["hit"] if len(facts) == 1 else None
    return dict(entity_id=row["entity_id"], signal_id=row["signal_id"], snapshot_id=row["snapshot_id"],
                status=row["status"], hit=hit if type(hit) is bool else None)


def capture_shadow(con, run_id, run, instant):
    """Forward-only save hook, after daily validation and any frozen pool projection."""
    if run["mode"] != "daily" or not _exists(con):
        return
    instant = _utc(instant)
    today = parse_timestamp(instant).astimezone(CHINA).date()
    decision = parse_timestamp(run["as_of"]).astimezone(CHINA)
    if (today.isoformat() != run["trade_date"] or _scheduled_closure(today)
            or decision.date() != today or decision.time() < time(15)
            or not _utc(run["as_of"]) <= instant < _utc(run["expires_at"])
            or not run.get("authorization_ref") or not run.get("session_evidence")):
        return
    items, _, head = _book(con, instant)
    for key, item in items.items():
        if (item["state"] != "观察中" or today <= parse_timestamp(item["created_at"]).astimezone(CHINA).date()
                or any(b["run_id"] == run_id for b in item["batches"])):
            continue
        frozen, = con.execute("SELECT frozen FROM runs WHERE id=?", (run_id,)).fetchone()
        source = json.loads(frozen)
        _check(source["mode"] == "daily" and _identity(source) == _identity(run)
               and all(source.get(k) == run[k] for k in ("authorization_ref", "session_evidence", "expires_at")),
               "影子批次须引用原留档日线")
        data = dict(original=_fingerprint(frozen), trade_date=run["trade_date"], as_of=run["as_of"],
                    batch_id=run["batch_id"], version=run["version"], rows=[_signal(r, item) for r in run["rows"]])
        head = _append(con, head, instant, "capture", key, data, run_id=run_id)


def _identity(batch):
    rows = sorted((r["signal_id"], r["snapshot_id"], r["entity_id"]) for r in batch["rows"])
    return batch["trade_date"], batch["as_of"], batch["batch_id"], batch["version"], rows


def _verify(item, base, report, recorded):
    spec, original = report["spec"], base["spec"]
    factor = _factor(report, item["group"], item["name"], item["horizon"])
    _check(spec["mode"] == "daily" and recorded > item["created_at"] and factor["version"] == item["version"]
           and report["evaluation"]["version"] == base["evaluation"]["version"]
           and all(spec[k] == original[k] for k in ("costs", "evaluation")),
           "前向复验须使用独立日线、相同原版本、成本和分割规则")
    first, last = spec["start_date"], spec["end_date"]
    batches = [b for b in item["batches"] if b["trade_date"] <= last]
    dates = sorted({b["trade_date"] for b in batches})
    _check(dates and first == dates[0] and last == dates[-1] and all(b["at"] <= recorded for b in batches),
           "须从建档后的首个观察日复验，不可截短或倒填")
    inputs = [b for b in report["inputs"] if first <= b["trade_date"] <= last]
    _check(sorted(map(_identity, inputs)) == sorted(map(_identity, batches))
           and all(b["version"] == item["version"] for b in inputs), "复验样本与当日冻结范围不符")
    if item["group"] != "原规则":
        versions = {b["pool_version"] for b in base["inputs"] if original["start_date"] <= b["trade_date"]
                    <= original["end_date"]}
        _check(len(versions) == 1 and None not in versions and {b["pool_version"] for b in inputs} == versions,
               "研究因子原版本已变更或缺失")
    calendar = spec["calendar"]["days"]
    start, end = date.fromisoformat(first), date.fromisoformat(last)
    expected = []
    for offset in range((end-start).days + 1):
        day = (start + timedelta(days=offset)).isoformat()
        _check(type(calendar.get(day)) is bool, "前向交易日历存在缺口")
        if calendar[day]:
            expected.append(day)
    _check(dates == expected, "前向观察缺少交易日或与复验日历不符")
    rows = [dict(r, trade_date=b["trade_date"]) for b in batches for r in b["rows"]]
    labels = [r for r in report["outcomes"]["rows"] if r["horizon"] == item["horizon"]]
    fields = ("entity_id", "signal_id", "snapshot_id", "status", "trade_date")
    _check(sorted(tuple(r[k] for k in fields) for r in rows) == sorted(tuple(r[k] for k in fields) for r in labels)
           and factor["total"] == len(rows) and factor["observed"] == sum(r["hit"] is not None for r in rows)
           and factor["hits"] == sum(r["hit"] is True for r in rows), "后验或因子命中与影子记录不符")
    issues = _issues(report, factor)
    tracked = {b["trade_date"] for b in item["batches"] if b["at"] <= recorded}
    if any(r["exit_date"] not in tracked for r in labels):
        issues.append("持有窗口尚未在本地前向记录中成熟")
    # Cohort batches were matched above. A different stock captured on the
    # same day cannot certify a late fill anywhere in the remaining window.
    through = {}
    for label in labels:
        if label["status"] == "eligible" and label["exit_date"] and label["exit_date"] > last:
            entity = label["entity_id"]
            through[entity] = max(through.get(entity, ""), label["exit_date"])
    captured = {b["original"] for b in item["batches"] if b["at"] <= recorded}
    if any(b["trade_date"] > last and b["original"] not in captured
           and any(through.get(r["entity_id"], "") >= b["trade_date"] for r in b["rows"])
           for b in report["inputs"]):
        issues.append("持有窗口缺少同股按时前向留档，不能用事后补录的日线复验")
    if (any(r["status"] == "eligible" and r["hit"] is None for r in rows)
            or any(r["status"] == "eligible" and (r["state"] != "mature" or r["execution"] != "simulated"
                   or r["net_pct"] is None or r["stress_pct"] is None) for r in labels)):
        issues.append("入选样本缺命中、成熟或可执行证据")
    return dict(days=len(dates), recorded=recorded, issues=issues, stability=_stability(factor), gain_pct=factor["gain_pct"],
                stress_gain_pct=factor["stress_gain_pct"])


def _reproduce_pair(con, item, report_id, instant):
    """A stored approval candidate may predate a correction to outcome handling."""
    base, created = _study(con, item["report"], instant)
    reproduce_study(con, base, created)
    report, recorded = _study(con, report_id, instant)
    reproduce_study(con, report, recorded)
    return _verify(item, base, report, recorded)


def _recheck(con, item, instant):
    previous = item["verified"]
    detail = _reproduce_pair(con, item, previous["report"], instant)
    _check(previous == dict(detail, report=previous["report"]), "复验结论与原登记不符，禁止审批")


def verify_shadow(db, candidate_id, report_id, now):
    with _transaction(db, now) as (con, instant):
        items, _, head = _book(con, instant)
        item = items[candidate_id]
        _check(item["state"] == "观察中", "已决定版本不接受替换报告")
        old = item.get("verified")
        if old and report_id == old["report"]:
            _recheck(con, item, instant)
            return
        detail = _reproduce_pair(con, item, report_id, instant)
        _check(not old or detail["days"] >= old["days"] and detail["recorded"] > old["recorded"],
               "不得以旧复验覆盖新证据")
        _append(con, head, instant, "verify", candidate_id, detail, study=report_id)


def _decision_target(con, item, action, active, head, instant):
    # Historical decisions replay their original state. Check current reproducibility
    # only on a new approval, separately at preview and before consuming confirmation.
    target = _target(item, action, active, head)
    if action == "shadow_approve":
        _recheck(con, item, instant)
    return target


def preview_decision(db, candidate_id, action, now):
    with _transaction(db, now) as (con, instant):
        items, active, head = _book(con, instant)
        item = items[candidate_id]
        return _view(item, active), _decision_target(con, item, action, active, head, instant)


def shadow_target(db, candidate_id, action, now):
    return preview_decision(db, candidate_id, action, now)[1]


def decide_shadow(db, candidate_id, action, code, now):
    """Only an independent owner confirmation can change this local registry."""
    from .owner import consume_confirmation

    with _transaction(db, now) as (con, instant):
        items, active, head = _book(con, instant)
        target = _decision_target(con, items[candidate_id], action, active, head, instant)
        owner = consume_confirmation(db, code, action, target, now)
        _check(isinstance(owner, str) and re.fullmatch("[0-9a-f]{32}", owner), "本人确认无效")
        _append(con, head, instant, action, candidate_id, dict(owner=_fingerprint(owner), target=target))


def public_shadows(db, now, demo):
    if demo or not db.exists():
        return []
    with _transaction(db, now) as (con, instant):
        items, active, _ = _book(con, instant)
        results = []
        for item in reversed(items.values()):
            view = _view(item, active)
            if view["ready"]:
                try:
                    _recheck(con, item, instant)
                except ValueError:
                    view.update(ready=False, state="复验待核")
                    view["failures"].append("原研究或前向复验无法按当时证据复现，暂停审批。请核对两份报告。")
            results.append(view)
        return results
