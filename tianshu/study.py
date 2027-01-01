"""Local research over immutable original decisions, never a path to rescore them."""
from collections import Counter
from datetime import date, time, timedelta
from decimal import Decimal
import json

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, normalized_id
from .journal import _checked_runs, _transaction, _utc
from .evaluation import evaluate_factors
from .events import events_for_connection, check_events
from .outcomes import calendar_conflict, evaluate_outcomes
from .review import _records as close_records
from .facts import _canonical, _check, _decision_sources, _fingerprint, _simulated_source
from . import pool_archive


def _authorize(spec, grant, now):
    _check(isinstance(spec, dict) and spec.keys() == {"mode", "start_date", "end_date", "horizons",
           "calendar", "conditions", "costs", "evaluation"} and spec["mode"] in ("historical", "daily"),
           "研究须使用原日线或历史留档，列明日期、窗口、成本、日历和评价依据")
    local = now.astimezone(CHINA)
    last_close = local.date() - timedelta(days=local.time() < time(15))
    first, last = (date.fromisoformat(spec[k]) for k in ("start_date", "end_date"))
    _check(first <= last <= last_close, "研究原判区间尚未收盘或日期不符")
    calendar = spec["calendar"]
    days = calendar["days"]
    _check(isinstance(days, dict) and days and isinstance(spec["conditions"], list),
           "缺少研究交易日历或逐日条件")
    sources = {calendar["source"], *(c["source"] for c in spec["conditions"])}
    _decision_sources(sources)
    _check(isinstance(grant, dict) and grant.keys() == {"mode", "start_date", "through_date", "sources",
           "local_analysis_and_archive", "valid_until", "evidence_ref"}
           and grant["mode"] == spec["mode"] and grant["local_analysis_and_archive"] is True
           and normalized_id(grant["evidence_ref"]) and parse_timestamp(grant["valid_until"]) > now
           and isinstance(grant["sources"], list) and sources <= set(grant["sources"])
           and all(not _simulated_source(s) for s in sources)
           and date.fromisoformat(grant["start_date"]) <= min(first, date.fromisoformat(min(days)))
           and date.fromisoformat(grant["through_date"]) >= max(last, date.fromisoformat(max(days))),
           "研究日历与成交条件需匹配用途、日期、全部来源和有效本地分析留档授权")
    return min(last_close.isoformat(), max(spec["end_date"], max(days)))


def _records(con, mode, start, through, instant):
    return con.execute("""SELECT id,frozen FROM runs WHERE mode=? AND trade_date BETWEEN ? AND ?
                       AND as_of<=? ORDER BY trade_date,batch_id""", (mode, start, through, instant))


def _interruptions(con, spec, runs, inputs, through, instant):
    """Share a security's timeline across observations, freezing each revision only once."""
    check_events(con)
    events = [e for e in events_for_connection(con, parse_timestamp(instant), False)
              if e["mode"] == spec["mode"] and (e["hold"] or e["action"] == "resolve")]
    if not events:
        return
    last_close = _utc(through + "T15:00:00+08:00")
    affected = {e["entity_id"] for e in events}
    history, anchors, first = {}, {}, {}
    for run, evidence in zip(runs, inputs):
        for row, identity in zip(run["rows"], evidence["rows"]):
            if row["entity_id"] not in affected:
                continue
            anchors[row["signal_id"]] = _utc(run["as_of"]), identity
            if run["trade_date"] <= spec["end_date"]:
                first.setdefault(row["entity_id"], identity)
                row["interruptions"] = history.setdefault(row["entity_id"], [])

    # events_for_connection is newest first, breaking equal times by descending
    # insertion order. Reverse it so same-time versions replay in chain order.
    for event in reversed(events):
        entity = event["entity_id"]
        if entity not in first:
            continue
        known = _utc(event["known_at"])
        if event["mode"] == "daily":
            known = max(known, event["imported_at"])
        if event["trade_date"] < spec["start_date"]:
            # A still active chain can predate every sampled decision.
            identity = first[entity]
        else:
            if event["signal_id"] not in anchors:
                continue
            decision, identity = anchors[event["signal_id"]]
            known = max(known, decision)
        if known > last_close:
            continue
        change = dict(known_at=known, recorded_at=event["imported_at"], hold=event["hold"],
                      chain=_fingerprint([event["signal_id"], event["root_id"]]),
                      digest=_fingerprint([event[k] for k in ("event_id", "signal_id", "known_at", "hold")]))
        history[entity].append(change)
        identity.setdefault("interruptions", []).append(change)


def _samples(con, spec, through, instant, *, continuous=True):
    runs, inputs = [], []
    has_pools = pool_archive._exists(con)
    for key, frozen in _records(con, spec["mode"], spec["start_date"], through, instant):
        run, = _checked_runs(con, key)
        if _utc(run.get("verified_at", run["as_of"])) > instant:
            continue
        _check(run.get("authorization_ref") and run.get("session_evidence") and run.get("frozen_inputs"),
               "原日线缺少当时授权、名册、交易日或证据原件，不能作为研究样本")
        evidence = {k: run[k] for k in ("mode", "trade_date", "batch_id", "as_of", "version")}
        evidence.update(original=_fingerprint(frozen), pool_version=None, pool_digest=None,
                        rows=[{k: r[k] for k in ("signal_id", "snapshot_id", "entity_id")} for r in run["rows"]])
        if run["mode"] == "daily":
            closed = next(close_records(con, key), None)
            if closed:
                _, report = closed
                if report.get("captured_at"):
                    captured = _utc(report["captured_at"])
                    if captured > instant:
                        continue
                    # Only the research copy receives the first local commit
                    # time. A late write cannot train an earlier test window.
                    if captured > _utc(run.get("verified_at", run["as_of"])):
                        run["captured_at"] = evidence["captured_at"] = captured
                stopped = {r["signal_id"]: r["risk_stop"] for r in report["rows"] if r.get("risk_stop")}
                if stopped:
                    evidence["stop_digest"] = _fingerprint(stopped)
                    for row in run["rows"]:
                        if row["signal_id"] in stopped:
                            row["risk_stop"] = stopped[row["signal_id"]]
        pool = has_pools and con.execute(
            "SELECT frozen,digest FROM pool_batches WHERE run_id=?", (key,)).fetchone()
        if pool:
            details = pool_archive._read(con, key, run, *pool)
            _check(details["as_of"] == run["as_of"] and len(details["rows"]) == len(run["rows"]),
                   "选股依据未关联完整原判批次")
            for row, detail in zip(run["rows"], details["rows"]):
                _check(all(row[k] == detail[k] for k in ("signal_id", "snapshot_id")),
                       "选股分项与原信号不匹配")
                row["patterns"] = detail["patterns"]
                if "candidate_values" in detail:
                    row["_candidate"] = dict(batch=key, basis=details["version"],
                                             values=detail["candidate_values"], market=details["candidate_market"])
                values = list(detail.get("research_values", {}).get("values") or ())
                if continuous and (pack := detail.get("extended")):
                    # Consume the frozen, time-checked individual scores. Never
                    # infer a missing observation from a pack average or a hit.
                    scores = {item["name"]: item["score"] for item in pack["values"]}
                    for name in [*scores, *pack["missing"]]:
                        values.append(dict(key="extended:" + name, name="扩展 · " + name,
                                           value=scores.get(name), version=pack["version"]))
                if values:
                    row["research_values"] = values
                    if continuous:
                        row["measurement_basis"] = details["version"]
            evidence.update(pool_version=details["version"], pool_digest=pool[1])
        inputs.append(evidence)
        runs.append(run)
    _interruptions(con, spec, runs, inputs, through, instant)
    return runs, inputs


def _validate_inputs(con, inputs):
    for original in inputs:
        row = con.execute("""SELECT id,frozen FROM runs WHERE mode=? AND trade_date=? AND batch_id=?""",
                          tuple(original[k] for k in ("mode", "trade_date", "batch_id"))).fetchone()
        _check(row and _fingerprint(row[1]) == original["original"], "研究引用的日线已缺失或更改")
        batch = json.loads(row[1])
        fields = ("signal_id", "entity_id", "snapshot_id")
        _check(all(batch[k] == original[k] for k in ("as_of", "version"))
               and [[r[k] for k in fields] for r in batch["rows"]] ==
               [[r[k] for k in fields] for r in original["rows"]], "研究输入的版本、快照或信号不一致")
        if original["pool_digest"]:
            pool = con.execute("SELECT digest FROM pool_batches WHERE run_id=?", (row[0],)).fetchone()
            _check(pool and pool[0] == original["pool_digest"], "研究引用的选股分项已缺失或更改")
        if "stop_digest" in original or "captured_at" in original:
            closed = next(close_records(con, row[0]), None)
            _check(closed, "研究引用的收盘留档已缺失")
            report = closed[1]
            if "captured_at" in original:
                _check(_utc(report["captured_at"]) == original["captured_at"], "研究引用的本机留档时点已更改")
            if "stop_digest" in original:
                _check(_fingerprint({r["signal_id"]: r["risk_stop"] for r in report["rows"]
                                    if r.get("risk_stop")}) == original["stop_digest"],
                       "研究引用的盘中否决已缺失或更改")


def save_study(db, spec, grant, now, *, before_commit=None):
    """Freeze assumptions, input identities and results together. Identical repetitions reuse a report."""
    try:
        through = _authorize(spec, grant, now)
        _check(db.exists(), "研究须先有已核对的收盘留档")
        with _transaction(db, now) as (con, instant):
            runs, inputs = _samples(con, spec, through, instant)
        # Training windows and stress comparisons do not hold the business writer lock.
        outcomes = evaluate_outcomes(runs, spec, now)
        _check(outcomes["signal_count"], "该用途和日期区间尚无可用原判信号")
        candidates, regimes = [], []
        evaluation = evaluate_factors(runs, outcomes, spec, candidates, regimes)
        report = dict(spec=spec, authorization=grant, inputs=inputs, outcomes=outcomes, evaluation=evaluation,
                      regimes=regimes)
        if candidates:
            report["candidates"] = candidates
        frozen, key = _canonical(report), _fingerprint(report)
        with _transaction(db, now) as (con, instant):
            _validate_inputs(con, inputs)
            # A scheduled analysis can outlast its grant while evaluating folds.
            if before_commit is not None:
                before_commit()
            con.execute("""CREATE TABLE IF NOT EXISTS study_reports(
                id TEXT PRIMARY KEY, mode TEXT NOT NULL, recorded_at TEXT NOT NULL,
                frozen TEXT NOT NULL, digest TEXT NOT NULL)""")
            existing = con.execute("SELECT mode,recorded_at,frozen,digest FROM study_reports WHERE id=?",
                                   (key,)).fetchone()
            if existing:
                _check(existing[0] == spec["mode"] and existing[1] <= instant and existing[2:] == (frozen, key),
                       "原报告内容或记录时间冲突，拒绝覆盖")
            else:
                con.execute("INSERT INTO study_reports VALUES(?,?,?,?,?)", (key, spec["mode"], instant, frozen, key))
                if spec["mode"] == "daily":
                    from .notice_queue import capture_learning
                    capture_learning(con, db, report, key, now)
        return key, not existing, outcomes["counts"]
    except (KeyError, TypeError, AttributeError, OverflowError, RecursionError, ArithmeticError) as exc:
        raise ValueError("研究证据、授权、数值或设置不完整") from exc


def _exists(con):
    return con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='study_reports'").fetchone()


def _read(con, row):
    key, mode, recorded, frozen, digest = row
    report = json.loads(frozen, parse_float=Decimal)
    _check(key == digest == _fingerprint(report) and mode == report["spec"]["mode"]
           and report["inputs"] and not report["evaluation"]["weights_changed"]
           and not report["evaluation"]["promoted"], "研究报告完整性校验失败")
    _authorize(report["spec"], report["authorization"], parse_timestamp(recorded))
    _validate_inputs(con, report["inputs"])
    return report


def reproduce_study(con, report, recorded):
    """Before governance, reconstruct only the research layer from frozen evidence."""
    now = parse_timestamp(recorded)
    spec = report["spec"]
    through = _authorize(spec, report["authorization"], now)
    # Legacy reports captured only the original 20-day measurement coverage.
    continuous = any("measurement_version" in d for d in report["evaluation"]["daily"])
    runs, inputs = _samples(con, spec, through, _utc(now), continuous=continuous)
    _check(inputs == report["inputs"], "复核时的原件范围与冻结样本不一致")
    outcomes = evaluate_outcomes(runs, spec, now)
    legacy = "window_basis" not in report["evaluation"]
    candidates = []
    regimes = [] if "regimes" in report else None
    _check(outcomes == report["outcomes"]
           and evaluate_factors(runs, outcomes, spec, candidates, regimes, legacy_windows=legacy) == report["evaluation"]
           and candidates == report.get("candidates", []) and regimes == report.get("regimes"),
           "后验或因子窗口无法按当时输入复现，禁止提交审批")


def check_studies(con):
    if _exists(con):
        for row in con.execute("SELECT id,mode,recorded_at,frozen,digest FROM study_reports"):
            _read(con, row)


def conflicting_report(report):
    # Only use the original inputs. A later import must not change an older report.
    return calendar_conflict(report["spec"], (item["trade_date"] for item in report["inputs"]))


def _basis(report):
    spec = report["spec"]
    versions = {(r["version"], r["pool_version"]) for r in report["inputs"]
                if r["trade_date"] <= spec["end_date"]}
    sources = {spec["calendar"]["source"], *(r["source"] for r in spec["conditions"])}
    return (spec["mode"], spec["start_date"], sorted(spec["horizons"]), spec["costs"],
            spec["evaluation"], report["evaluation"]["version"], versions, spec["calendar"]["source"], sources)


def _changes(con, row, report):
    """Compare adjacent frozen studies only. Never pool returns or rescore labels."""
    prior = con.execute("""SELECT id,mode,recorded_at,frozen,digest FROM study_reports
        WHERE mode=? AND recorded_at<=? AND rowid<(SELECT rowid FROM study_reports WHERE id=?)
        ORDER BY recorded_at DESC,rowid DESC LIMIT 1""", (row[1], row[2], row[0])).fetchone()
    if not prior:
        return dict(reason="同一用途下尚无上期留档，暂不计算样本增减")
    try:
        old = _read(con, prior)
    except (ValueError, KeyError, TypeError):
        return dict(reason="上期留档未通过完整性核验，无法比较样本")
    original, current = old["spec"], report["spec"]
    def suppliers(spec):
        return {(item["trade_date"], item["entity_id"]): item["source"] for item in spec["conditions"]}

    former, latest = suppliers(original), suppliers(current)
    if (conflicting_report(old) or _basis(old) != _basis(report)
            or any(former[k] != latest[k] for k in former.keys() & latest.keys())
            or original["end_date"] > current["end_date"]
            or not original["calendar"]["days"].items() <= current["calendar"]["days"].items()):
        return dict(reason="上期与本期的样本范围、来源、日历、版本或研究假设不一致，暂不比较")

    def samples(study):
        fields = ("signal_id", "snapshot_id", "entity_id", "trade_date", "as_of", "version", "horizon")
        return {tuple(r[k] for k in fields): r for r in study["outcomes"]["rows"]}

    before, after = samples(old), samples(report)
    if (not before.keys() <= after.keys() or len(before) != old["outcomes"]["counts"]["total"]
            or len(after) != report["outcomes"]["counts"]["total"]):
        return dict(reason="原判或快照无法逐项对齐，未把缺失记录计作剔除")
    added, matured, lost, included, exclusions = set(), 0, 0, 0, Counter()
    for key, item in after.items():
        previous = before.get(key, {})
        if not previous:
            added.add(item["signal_id"])
        matured += item["state"] == "mature" and previous.get("state") != "mature"
        lost += item["state"] != "mature" and previous.get("state") == "mature"
        if item["execution"] == "simulated":
            included += previous.get("execution") != "simulated"
        elif previous.get("execution") == "simulated":
            exclusions[item["trade_date"], item["horizon"], item["reason"]] += 1
    return dict(previous_at=prior[2], previous_end=original["end_date"], added_signals=len(added),
                newly_mature=matured, no_longer_mature=lost, included=included,
                excluded=sum(exclusions.values()), exclusions=[
                    dict(trade_date=day, horizon=h, reason=reason, count=n)
                    for (day, h, reason), n in sorted(exclusions.items())])


def public_studies(db, now, demo, report_id=None):
    """The client receives no permit, file reference, raw calendar, declarations or evidence."""
    if demo or not db.exists():
        return [] if report_id is None else None
    with _transaction(db, now) as (con, instant):
        if not _exists(con):
            return [] if report_id is None else None
        if report_id is None:
            return [dict(id=key, mode=mode, recorded_at=recorded)
                    for key, mode, recorded in con.execute("""SELECT id,mode,recorded_at FROM study_reports
                    WHERE recorded_at<=? ORDER BY recorded_at DESC,rowid DESC""", (instant,))]
        row = con.execute("""SELECT id,mode,recorded_at,frozen,digest FROM study_reports
                            WHERE id=? AND recorded_at<=?""", (report_id, instant)).fetchone()
        if not row:
            return None
        report = _read(con, row)
        spec = report["spec"]
        identity = dict(id=row[0], mode=row[1], recorded_at=row[2], start_date=spec["start_date"],
                        end_date=spec["end_date"])
        if conflicting_report(report):
            return dict(identity, calendar_conflict=True)
        return dict(identity, **{k: report[k] for k in ("candidates", "regimes") if k in report},
                    settings=spec["evaluation"], changes=_changes(con, row, report),
                    costs={k: str(v) if v is not None else None for k, v in spec["costs"].items()},
                    outcomes=report["outcomes"], evaluation=report["evaluation"])
