"""Local read-only Bollinger/Williams research and frozen-signal shadow replay."""
import argparse
from collections import Counter, defaultdict
from datetime import date, datetime, time
from math import comb
from statistics import mean

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from . import evaluation as ev, outcomes, shadow, study
from .batch import _read
from .boll_williams import GROUP, NAMES, VERSION, _bar, _series
from .chart_evidence import _chain
from .collection_state import decode, private_read
from .facts import _canonical, _check, _fingerprint, _scheduled_closure, _utc
from .research_validation import _paired_path


def _header(mode):
    return dict(formula=VERSION, variants=list(NAMES), mode=mode, research_only=True,
                promoted=False, weights_changed=False, forward_verified=False)


def _observed(items, source, now, *, trace=None):
    """For dated local observations only. Never construct point-in-time execution labels."""
    days, bars = [], []
    for item in items:
        d = date.fromisoformat(item["trade_date"])
        _check(d < now.astimezone(CHINA).date() and not _scheduled_closure(d)
               and (not days or d.isoformat() > days[-1]) and item["entity_id"] == items[0]["entity_id"],
               "历史日线未收盘、混股、重复或乱序")
        if item.get("ready_time"):
            _check(item["source_time"], "日线末条只有盘中时刻")
        days.append(d.isoformat())
        # Local TDX pages may report auction volume. Do not treat it as full-day OBV.
        volume = item["volume_shares"] if source == "ths" else None
        _check(item["volume_shares"] != 0, "零成交日不可拼接")
        bars.append(_bar(item["close_cny_unadjusted"], item["high_cny"], item["low_cny"], volume))
    events, coverage = [], Counter()
    for day, state in zip(days, _series(bars)):
        entries = state["entries"]
        if trace is not None:
            trace.append(tuple(entries[k] for k in NAMES))
        coverage.update(k for k, v in entries.items() if v is not None)
        if any(entries.values()) or state["exits"]:
            events.append(dict(day=day, entries=entries, exits=state["exits"]))
    return dict(entity_id=items[0]["entity_id"], start=days[0], end=days[-1],
                ready={k: coverage[k] for k in NAMES}, last=state, events=events)


def history(spec, source, now, *, process=None):
    """Read the project's existing private history configuration, with explicit provenance."""
    from . import history_local, history_market, history_research
    rows = []
    if source == "ths":
        groups = defaultdict(dict)
        requested = set()
        for meta_path, raw_path in spec["receipts"]:
            meta = decode(private_read(meta_path))
            requested.update(meta.get("entities") or [meta["entity"]])
            for item in history_research.load_receipt(meta, private_read(raw_path), now):
                by_day = groups[item["entity_id"]]
                _check(item["trade_date"] not in by_day, "同股同日重复回执")
                by_day[item["trade_date"]] = item
        count = len(requested)
        streams = ([g[d] for d in sorted(g)] for _, g in sorted(groups.items()))
    else:
        _check(source == "tdx", "须指定现有历史来源")
        cfg = spec["market_receipts"]
        market, windows = history_market.snapshot(cfg), {}
        history_local.attach_windows(market, cfg["local_days"], windows)
        if cfg.get("short_days"):
            history_local.attach_tails(market, cfg["short_days"], windows)
        read_at = parse_timestamp(market["local_history"]["read_at"])
        _check(read_at <= now and read_at.astimezone(CHINA).date().isoformat() > market["day"],
               "本地历史切片须在末日之后读取")
        count = len(market["rows"])
        streams = (history_local.window_items(windows[code][0], code) for code in sorted(windows))
    if process is not None:
        return process(streams, source, now, count)
    failures = Counter()
    for items in streams:
        try:
            rows.append(_observed(items, source, now))
        except ValueError:
            failures["日线缺证或内容冲突"] += 1
    _check(count > 0, "没有历史样本范围")
    return dict(_header("history"), source=source, requested=count, usable=len(rows),
                missing_or_rejected=count-len(rows), rejected=dict(failures), rows=rows,
                scope="历史原价观察，连续性、复权和原判时点未经证实，不计算收益",
                volume="日线股数" if source == "ths" else "全日口径待核，停用OBV分支")


def _unavailable(run, row, cal_at, condition):
    day = run["trade_date"]
    decision = parse_timestamp(run["as_of"])
    if not condition or max(cal_at, parse_timestamp(condition["known_at"])) > decision:
        return "原判时缺开市或交易条件证据"
    if condition["trade_status"] != "traded" or condition["corporate_action"] is not False:
        return "停退市、权益变更或除权证据不足"
    adj = row.get("adjustment")
    if adj and (adj["action"] != "none" or _chain([(run, row)]) or parse_timestamp(adj["received_time"]) > decision):
        return "复权依据冲突或当时不可知"
    if not row.get("name"):
        return "缺证券身份"
    if parse_timestamp(row["received_time"]) > decision:
        return "原判后才收到日线"
    bar = row.get("bar") or {}
    if "source_time" in bar or "received_time" in bar:
        start = datetime.combine(date.fromisoformat(day), time(15), CHINA)
        if not (start <= parse_timestamp(bar["source_time"]) <= parse_timestamp(bar["received_time"]) <= decision):
            return "附加日线未在原判前收盘到件"
    return None


def _contiguous(a, b, prior):
    old_run, old = a
    run, row = b
    prev = old_run["trade_date"]
    available = max(parse_timestamp(old_run.get(k, old_run["as_of"])) for k in ("verified_at", "captured_at"))
    if (available >= parse_timestamp(run["as_of"]) or prior.get(run["trade_date"]) != prev
            or old["name"] != row["name"]
            or ev._value(row["prior"]) != ev._value(old["price"])):
        return False
    if row.get("adjustment"):
        if row["adjustment"]["previous_trade_date"] != prev:
            return False
        if old.get("adjustment") and _chain([a, b]):
            return False
    return True


def _marks(runs, spec, now):
    cal_at, _, days, segments = outcomes._calendar(spec["calendar"], now)
    conditions = outcomes._conditions(spec["conditions"], set(days), now)
    prior = {b: a for a, b in zip(days, days[1:]) if segments[a] == segments[b]}
    groups, marks = defaultdict(list), {}
    for run in runs:
        day = run["trade_date"]
        if day <= spec["end_date"]:
            for row in run["rows"]:
                groups[row["entity_id"]].append((run, row))

    def flush(part):
        bars = []
        for _, row in part:
            bar = row.get("bar") or {}
            _check(bar.get("close") is None or ev._value(bar["close"]) == ev._value(row["price"]),
                   "收盘不一致")
            bars.append(_bar(row["price"], bar.get("high"), bar.get("low"), bar.get("volume")))
        for (_, row), mark in zip(part, _series(bars)):
            marks[row["signal_id"]] = mark
        part.clear()

    for entity, pairs in groups.items():
        part = []
        for pair in sorted(pairs, key=lambda p: p[0]["trade_date"]):
            run, row = pair
            day = run["trade_date"]
            reason = _unavailable(run, row, cal_at, conditions.get((entity, day)))
            if reason or (part and not _contiguous(part[-1], pair, prior)):
                flush(part)
            if reason:
                marks[row["signal_id"]] = dict(entries=dict.fromkeys(NAMES), exits=None, bars=0, missing=reason)
            else:
                part.append(pair)
        flush(part)
    return marks


def _shadow_rows(runs, spec, marks):
    copies, signals = [], []
    for run in runs:
        if not spec["start_date"] <= run["trade_date"] <= spec["end_date"]:
            continue
        rows = []
        for row in run["rows"]:
            mark = marks[row["signal_id"]]
            additions = [dict(group=GROUP, name=k, hit=v) for k, v in mark["entries"].items()]
            original = row.get("patterns", [])
            _check(not any(p["group"] == GROUP for p in original), "原留档研究组重名")
            projected = dict(row, patterns=original + additions)
            rows.append(projected)
            # Match by group and name on the original signal/snapshot; no database capture or approval.
            hits = {p["name"]: shadow._signal(projected, p)["hit"] for p in additions}
            signals.append(dict(mark, entries=hits, trade_date=run["trade_date"], version=run["version"],
                                **{k: row[k] for k in ("signal_id", "snapshot_id", "status", "entity_id")}))
        copies.append(dict(run, rows=rows))
    return copies, signals


def _overlap(rows, key):
    # Jaccard only on the common, known support. Two empty sets have no estimate.
    refs = sorted({k for r in rows for k in r["features"] if k[0] != GROUP})
    result = []
    for ref in [None, *refs]:
        common = both = union = candidate = other = 0
        for r in rows:
            left = ev._hit(r, key)
            right = r["eligible"] if ref is None else ev._hit(r, ref)
            if left is None or right is None:
                continue
            common += 1
            both += left and right
            union += left or right
            candidate += left
            other += right
        group, name = ref or ("原判", "eligible")
        result.append(dict(group=group, name=name, common=common, unknown=len(rows)-common,
                           candidate=candidate, reference=other, both=both, union=union,
                           jaccard=both/union if union else None))
    return result


def _observation(labels, marks, name):
    hits = [r for r in labels if marks[r["signal_id"]]["entries"][name] is True]
    visible = [ev._value(r["observed_pct"]) for r in hits
               if r["state"] == "mature" and r["observed_pct"] is not None]
    # Original vetoes stay vetoes. A subsequent price change is not a trade.
    unknown = sum(marks[r["signal_id"]]["entries"][name] is None for r in labels)
    return dict(total=len(labels), unknown=unknown, hit_count=len(hits),
                hit_days=len({r["trade_date"] for r in hits}),
                status=dict(Counter(r["status"] for r in hits)),
                state=dict(Counter(r["state"] for r in hits)),
                execution=dict(Counter(r["execution"] for r in hits)),
                reasons=dict(Counter(r["reason"] for r in hits if r["reason"])),
                delisted=sum(r["delisted"] for r in hits),
                invalidated=sum(r["invalidated"] is True for r in hits),
                observed_count=len(visible),
                price_change_pct=ev._display(mean(visible)) if hits and len(visible) == len(hits) else None)


def _paths(profile, key, by_day, days, opts, family):
    # Fix the grid before examining the signals or returns. The next decision
    # must be strictly later than the previous exit, even across fold boundaries.
    horizon = profile["horizon"]
    starts = days[opts["train_days"]+horizon::horizon+1]
    paths = dict(grid_days=starts, invested_days=0, net=None, stress=None, adjusted_sign_p=None)
    if profile["failures"]:
        return paths
    pairs = {"net": [], "stress": []}
    for day in starts:
        base = [r for r in by_day[day] if r["eligible"]]
        hits = [r for r in base if ev._hit(r, key) is True]
        paths["invested_days"] += bool(hits)
        # With complete evidence, an empty selection is cash. A missing label
        # or unknown hit already invalidates the entire comparison in _profiles.
        for field, series in pairs.items():
            selected = mean(r[field] for r in hits) if hits else 0
            baseline = mean(r[field] for r in base) if base else 0
            series.append((float(selected), float(baseline)))
    if not paths["invested_days"]:
        return paths
    for field, series in pairs.items():
        paths[field] = _paired_path(series)
    # Descriptive only. Disjoint periods need not be statistically independent.
    paths.update(sign_diagnostic(pairs["net"], family))
    return paths


def sign_diagnostic(series, family):
    paths = dict(adjusted_sign_p=None)
    n = sum(x != y for x, y in series)
    wins = sum(x > y for x, y in series)
    paths.update(non_ties=n, wins=wins)
    if n:
        paths["adjusted_sign_p"] = min(1., family * sum(comb(n, k) for k in range(wins, n+1)) / 2**n)
    return paths


def _profile(version, horizon, by_day, days, opts, key):
    # Isolate siblings, so that a training match to 1.0 cannot suppress 2.0.
    # Order original references before the probe for training-only de-duplication.
    group = max([k[0] for rows in by_day.values() for r in rows for k in r["features"]]) + GROUP
    probe = (group, key[1])
    projected = {}
    for day, rows in by_day.items():
        projected[day] = []
        for row in rows:
            features = {k: v for k, v in row["features"].items() if k[0] != GROUP}
            features[probe] = row["features"][key]
            projected[day].append(dict(row, features=features))
    profiles = ev._profiles(version, horizon, projected, days, opts, [], 0)
    profile = next(p for p in profiles if p["group"] == group)
    return dict(profile, group=GROUP)


def _evaluate(runs, spec, now):
    """Evaluate each formula separately on the same frozen population, without rescoring."""
    opts = ev._settings(spec)
    runs = [r for r in runs if r["mode"] == spec["mode"]]
    labels = outcomes.evaluate_outcomes(runs, spec, now)
    _check(labels["signal_count"], "区间无已收盘的同用途留档")
    marks = _marks(runs, spec, now)
    copies, signals = _shadow_rows(runs, spec, marks)
    days, groups, digest = ev._join(copies, labels, spec)
    by_cohort = defaultdict(list)
    for row in labels["rows"]:
        by_cohort[row["version"], row["horizon"]].append(row)
    family = len(NAMES)*len(groups)
    results = []
    for (version, horizon), samples in sorted(groups.items()):
        rows = [r for group in samples.values() for r in group]
        cohort = by_cohort[version, horizon]
        by_day = defaultdict(list)
        for label in cohort:
            by_day[label["trade_date"]].append(label)
        for name in NAMES:
            key = (GROUP, name)
            profile = _profile(version, horizon, samples, days, opts, key)
            # Independent coverage of ALL formula hits by test period. Never
            # use original selection, risk status, or future P&L to filter this view.
            for fold in profile["folds"]:
                test = [r for d in days if fold["test_start"] <= d <= fold["test_end"] for r in by_day[d]]
                fold["hit_outcomes"] = _observation(test, marks, name)
            profile.update(overlap=_overlap(rows, key),
                           hit_outcomes=_observation(cohort, marks, name),
                           paths=_paths(profile, key, samples, days, opts, family))
            results.append(profile)
    return dict(_header(spec["mode"]), counts=labels["counts"], shadow=signals,
                digest=_fingerprint([VERSION, digest, signals]), results=results,
                family_size=family, costs=spec["costs"], evaluation=opts,
                scope="全部原判仅观察，模拟仅限原入选且成交证据完整的样本，退出线只记事件",
                overfit="各版本独立滚动，训练去重，留出持有期。多重比较只涵盖本次，未锁定独立留出集")


def replay(db, spec, grant, now):
    through = study._authorize(spec, grant, now)
    # The grant covers the calendar, including warm-up and label days.
    scope = dict(spec, start_date=min(spec["start_date"], min(spec["calendar"]["days"])))
    with _read(db) as con:
        runs, inputs = study._samples(con, scope, through, _utc(now))
        study._validate_inputs(con, inputs)
    report = _evaluate(runs, spec, now)
    return dict(report, inputs_digest=_fingerprint(inputs))


def main(argv=None):
    parser = argparse.ArgumentParser(description="布林威廉独立日线研究，只读，不联网，不晋级")
    sub = parser.add_subparsers(dest="action", required=True)
    hist = sub.add_parser("history", help="读取已保存的历史原价观察，不计算收益")
    hist.add_argument("config", help="已有私有 history 配置")
    hist.add_argument("--source", choices=("ths", "tdx"), required=True)
    sha = sub.add_parser("shadow", help="复用研究日历及授权，只读回放已冻结日线")
    sha.add_argument("config", help="既有 study 规格，日历须覆盖预热至后验")
    sha.add_argument("--grant", required=True, help="配套 study 用途授权文件")
    sha.add_argument("--db", required=True, help="现有冻结日线库")
    args = parser.parse_args(argv)
    try:
        config = decode(private_read(args.config))
        now = datetime.now(CHINA)
        if args.action == "history":
            report = history(config, args.source, now)
        else:
            grant = decode(private_read(args.grant))
            report = replay(args.db, config, grant, now)
            study._authorize(config, grant, datetime.now(CHINA))
        print(_canonical(report))
    except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, ArithmeticError):
        parser.exit(2, "研究未执行，请核对私有文件权限、用途授权、日线时点与证据完整性。\n")


if __name__ == "__main__":
    main()
