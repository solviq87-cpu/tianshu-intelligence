"""Read-only walk-forward diagnostics on frozen decisions and independently timed labels."""

from collections import Counter, defaultdict
from datetime import date, datetime, time
from decimal import Context, Decimal, InvalidOperation, localcontext
from fractions import Fraction
from statistics import mean

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .facts import _check, _fingerprint

VERSION = "1.0.0"
_MEASUREMENT_VERSION = "1.0.0"
_REGIMES = ("进攻", "防守", "趋势", "均值回归", "中性")
_PARAMS = {"train_days", "test_days", "min_samples", "min_folds", "correlation_pct", "shift_points"}


def _settings(spec):
    opts = spec["evaluation"]
    _check(isinstance(opts, dict) and opts.keys() == _PARAMS | {"baseline"}
           and opts["baseline"] == "eligible"
           and all(type(opts[k]) is int and 0 < opts[k] < 2**53 for k in _PARAMS)
           and opts["correlation_pct"] <= 100 and opts["shift_points"] <= 100,
           "须明确原入选基线、滚动交易日数、最小样本与窗口数、相关百分比和扰动分值")
    return opts


def _value(raw):
    _check(type(raw) in (int, str, Decimal), "收益须为十进制百分点")
    value = Decimal(raw)
    _check(value.is_finite() and abs(value.as_tuple().exponent) <= 256 and abs(value.adjusted()) <= 256,
           "收益数值超出范围")
    return Fraction(value)


def _display(value):
    if value is None:
        return None
    with localcontext(Context(prec=16)):
        return str(Decimal(value.numerator) / value.denominator)


def _features(row):
    """Use the original binary verdict, including unknowns. No rule is rescored."""
    features = {}
    for source in ("rules", "patterns"):
        for item in row.get(source, []):
            rule = source == "rules"
            key = ("原规则" if rule else item["group"], item["name"])
            hit = item["hit"]
            _check(key not in features and all(isinstance(x, str) and x for x in key)
                   and (type(hit) is bool or hit is None), "原规则、研究组或命中状态不唯一")
            if rule:
                score, threshold = item["score"], item["threshold"]
                _check(type(score) is type(threshold) is int and hit is (score >= threshold),
                       "原规则分与冻结命中不符")
                features[key] = (hit, score - threshold)
            else:
                features[key] = (hit, None)
    return features


def _join(runs, outcomes, spec):
    """Retain failures and non-selections in the denominator; never fill by ticker alone."""
    days = outcomes["trading_days"]
    _check(days == sorted(set(days)), "交易日序列重复或乱序")
    index = {day: i for i, day in enumerate(days)}
    horizons = spec["horizons"]
    _check(horizons and len(set(horizons)) == len(horizons)
           and all(type(h) is int and h > 0 for h in horizons), "交易日持有期无效")
    originals, stamps = {}, []
    for batch, run in enumerate(runs):
        day = run["trade_date"]
        if run["mode"] != spec["mode"] or not spec["start_date"] <= day <= spec["end_date"]:
            continue
        as_of = parse_timestamp(run["as_of"])
        _check(as_of.astimezone(CHINA).date().isoformat() == day, "判定时间与交易日不符")
        frozen = run.get("regime") or {}
        regime = frozen.get("regime") if isinstance(frozen, dict) and frozen.get("missing") == [] else None
        if regime not in _REGIMES:
            regime = "缺证"
        for row in run["rows"]:
            signal = row["signal_id"]
            _check(signal not in originals, "原判信号重复")
            originals[signal] = (day, run["version"], as_of, row, _features(row), batch, regime)
            stamps.append([signal, row["snapshot_id"], run["version"], run["as_of"], row["status"],
                           row.get("rules", []), row.get("patterns", [])])
            if row.get("research_values"):
                stamps[-1].append(row["research_values"])
                if row.get("measurement_basis"):
                    stamps[-1].append([_MEASUREMENT_VERSION, row["measurement_basis"]])
    seen, groups = set(), defaultdict(lambda: defaultdict(list))
    labels = sorted(outcomes["rows"], key=lambda s: (s["signal_id"], s["horizon"]))
    for result in labels:
        signal, horizon = result["signal_id"], result["horizon"]
        day, version, as_of, row, features, batch, regime = originals[signal]
        _check(horizon in horizons and type(horizon) is int and (signal, horizon) not in seen
               and result["mode"] == spec["mode"] and result["trade_date"] == day
               and result["version"] == version and parse_timestamp(result["as_of"]) == as_of
               and all(result[k] == row[k] for k in ("snapshot_id", "entity_id", "status")),
               "后验与原信号、证券、快照或持有期不符")
        seen.add((signal, horizon))
        state = result["state"]
        _check(state in ("mature", "unknown", "pending"), "后验成熟状态未知")
        known = net = stress = None
        if state == "mature":
            pos = index[day] + horizon
            _check(pos < len(days) and days[pos] == result["exit_date"], "后验日期与交易日持有期不符")
            known = parse_timestamp(result["known_at"])
            _check(known >= datetime.combine(date.fromisoformat(days[pos]), time(15), CHINA),
                   "后验可知时刻早于成熟收盘")
            if row["status"] == "eligible" and result["execution"] == "simulated":
                net = _value(result["net_pct"])
                if result["stress_pct"] is not None:
                    stress = _value(result["stress_pct"])
                    _check(stress <= net, "压力成本反而增加收益")
        groups[version, horizon][day].append(dict(features=features, as_of=as_of, known=known,
            batch=batch, regime=regime, execution=result.get("execution"), delisted=result.get("delisted") is True,
            invalidated=result.get("invalidated") is True, candidate=row.get("_candidate"),
            measurements=row.get("research_values", []), basis=row.get("measurement_basis"),
            eligible=row["status"] == "eligible", net=net, stress=stress, state=state))
    _check(len(seen) == len(originals) * len(horizons), "后验遗漏原信号或持有期")
    dates = [day for day in days if spec["start_date"] <= day <= spec["end_date"]]
    return dates, groups, _fingerprint([VERSION, spec, sorted(stamps), labels, days])


def _ranks(values):
    """Twice the centered midranks, including exact ties."""
    order = sorted(range(len(values)), key=values.__getitem__)
    ranks = [0] * len(values)
    start = 0
    while start < len(order):
        end = start + 1
        while end < len(order) and values[order[end]] == values[order[start]]:
            end += 1
        for i in order[start:end]:
            ranks[i] = start + end - len(order)
        start = end
    return ranks, sum(x*x for x in ranks)


def _rank_ic(left, right):
    a, aa = left
    b, bb = right
    if not (aa and bb):
        return None
    with localcontext(Context(prec=34)) as context:
        correlation = Decimal(sum(x*y for x, y in zip(a, b))) / Decimal(aa*bb).sqrt()
        context.prec = 16
        return str(+correlation)


def _daily(version, horizon, day, rows, minimum):
    count = Counter(r["state"] for r in rows)
    eligible = sum(r["eligible"] for r in rows)
    usable = [r for r in rows if r["net"] is not None]
    net = stress = None
    if eligible != len(usable) or eligible < minimum:
        note = "原入选可执行样本不足或覆盖不全，不能判定净收益"
    else:
        net = mean(r["net"] for r in usable)
        note = "原入选等权模拟扣费后" + ("为正" if net > 0 else "为负" if net < 0 else "持平")
        if all(r["stress"] is not None for r in usable):
            stress = mean(r["stress"] for r in usable)
            note += "，压力成本下" + ("仍为正" if stress > 0 else "为负" if stress < 0 else "持平")
        else:
            note += "，压力成本未核实"
    result = dict(version=version, trade_date=day, horizon=horizon, total=len(rows), eligible=eligible,
                  executable=len(usable), missing=eligible-len(usable), mature=count["mature"],
                  pending=count["pending"], unknown=count["unknown"], net_pct=_display(net),
                  stress_pct=_display(stress), summary=note + "。未调整正式权重。", weights_changed=False)
    # A continuous observation is neither a hit nor a direction. Keep missing
    # and vetoed names in coverage, but never select survivors for correlation.
    coverage, values, bases = {}, defaultdict(list), defaultdict(set)
    for row in rows:
        seen = set()
        for item in row["measurements"]:
            key = item["key"]
            entry = coverage.setdefault(key, dict(name=item["name"], measured=0, mature=0, executable=0))
            _check(key not in seen and entry["name"] == item["name"], "研究量值重复或名称不一致")
            seen.add(key)
            if item["value"] is not None:
                entry["measured"] += 1
                entry["mature"] += row["state"] == "mature"
                entry["executable"] += row["net"] is not None
                if net is not None and row["net"] is not None and row["basis"]:
                    values[key].append(_value(item["value"]))
                    bases[key].add((row["as_of"], row["basis"], item.get("version")))
    if coverage:
        result["measurement_coverage"] = list(coverage.values())
        if any(r["basis"] for r in rows):
            result["measurement_version"] = _MEASUREMENT_VERSION
    definitions = {}
    if values:
        # Same order as usable. All eligible names must be executable and
        # measured at one decision time, under one immutable definition.
        returns = _ranks([r["net"] for r in usable])
        stressed = _ranks([r["stress"] for r in usable]) if stress is not None else None
        for key, observations in values.items():
            if len(observations) == eligible and len(bases[key]) == 1:
                _, pool, score = next(iter(bases[key]))
                definitions[key] = (pool, score)
                ranks = _ranks(observations)
                coverage[key]["rank_ic"] = _rank_ic(ranks, returns)
                coverage[key]["stress_rank_ic"] = _rank_ic(ranks, stressed) if stressed else None
    # Keep the measurement keys and versions internal to the evaluator.
    if "measurement_version" not in result:
        return result, {}
    return result, {key: (definitions.get(key), entry) for key, entry in coverage.items()}


def _duplicates(bits, n, retained, percent):
    # Squared Pearson correlation of two non-constant binary vectors (phi).
    # Compare exact integers, including the caller's boundary and inverse matches.
    a = bits.bit_count()
    for key, other in retained.items():
        b = other.bit_count()
        cross = n * (bits & other).bit_count() - a * b
        if 10000 * cross**2 >= percent**2 * a * b * (n-a) * (n-b):
            return " · ".join(key)
    return None


def _hit(row, key):
    return row["features"].get(key, (None, None))[0]


def _fold(key, train, test, retained, window, opts):
    """Correlation decisions use the training fold only, in a fixed order."""
    minimum = opts["min_samples"]
    errors = list(window["failures"])
    train_hits = [_hit(r, key) for r in train]
    test_hits = [_hit(r, key) for r in test]
    n, count = len(train), train_hits.count(True)
    duplicate = None
    if None in train_hits or None in test_hits:
        errors.append("因子证据不全")
    if min(count, n-count) < minimum:
        errors.append("训练命中或对照样本不足")
    elif not window["train_missing"] and None not in train_hits:
        bits = int("".join("1" if h else "0" for h in train_hits), 2)
        duplicate = _duplicates(bits, n, retained, opts["correlation_pct"])
        if duplicate:
            errors.append("训练窗相关性去重")
        else:
            retained[key] = bits
    hits = [r for r, hit in zip(test, test_hits) if hit is True]
    other = [r for r, hit in zip(test, test_hits) if hit is False]
    if min(len(hits), len(other)) < minimum:
        errors.append("测试命中或消融对照样本不足")
    detail = dict(window, failures=errors, train_hits=count, hits=len(hits), duplicate_of=duplicate,
                  baseline_pct=None, net_pct=None, gain_pct=None, stress_pct=None, stress_gain_pct=None,
                  without_pct=None, ablation_delta_pct=None, lower_pct=None, upper_pct=None)
    if errors:
        return detail, None
    baseline, net = (mean(r["net"] for r in cohort) for cohort in (test, hits))
    stressed, pressure = (mean(r["stress"] for r in cohort) for cohort in (test, hits))
    # Remove the hit cohort from the original eligible pool, not a member
    # from the production ensemble (which may never be renormalized).
    without = mean(r["net"] for r in other)
    gain, stress_gain = net - baseline, pressure - stressed
    detail.update(baseline_pct=_display(baseline), net_pct=_display(net), gain_pct=_display(gain),
                  stress_pct=_display(pressure), stress_gain_pct=_display(stress_gain),
                  without_pct=_display(without), ablation_delta_pct=_display(baseline - without))
    if key[0] == "原规则":
        for label, shift in (("lower", -opts["shift_points"]), ("upper", opts["shift_points"])):
            cohort = [r["net"] for r in test if r["features"][key][1] >= shift]
            detail[label + "_n"] = len(cohort)
            if len(cohort) >= minimum:
                detail[label + "_pct"] = _display(mean(cohort))
    return detail, (gain, stress_gain)


def _windows(days, horizon, by_day, opts):
    length, step = opts["train_days"], opts["test_days"]
    for i in range(length+horizon, len(days), step):
        # The last training signal matures before the very first test day.
        left = days[i-length-horizon:i-horizon]
        right = days[i:i+step]
        train = [r for day in left for r in by_day.get(day, []) if r["eligible"]]
        test = [r for day in right for r in by_day.get(day, []) if r["eligible"]]
        start = min((r["as_of"] for r in by_day.get(right[0], [])), default=None)
        late = sum(r["net"] is not None and (start is None or r["known"] >= start) for r in train)
        train_missing = sum(r["net"] is None for r in train)
        test_missing = sum(r["net"] is None for r in test)
        gaps = sum(day not in by_day for day in left + right)
        errors = []
        if gaps:
            errors.append("交易日缺原判留档")
        if late:
            errors.append("训练标签在测试开始前尚不可知")
        if train_missing or test_missing:
            errors.append("原入选标签未成熟或无法执行，缺少可比样本")
        if any(r["net"] is not None and r["stress"] is None for r in train + test):
            errors.append("缺少明确压力成本")
        if len(right) < step:
            errors.append("测试窗尚未完整")
        window = dict(train_start=left[0], train_end=left[-1], test_start=right[0], test_end=right[-1],
                      purged=horizon, train_n=len(train), test_n=len(test), train_missing=train_missing + late,
                      test_missing=test_missing, late=late, day_gaps=gaps, failures=errors)
        yield train, test, window


def _profiles(version, horizon, by_day, days, opts, windows, closed):
    rows = [r for samples in by_day.values() for r in samples]
    keys = sorted({key for r in rows for key in r["features"]}, key=lambda k: (k[0] != "原规则", k))
    calendar_gap = not by_day.keys() <= set(days)
    folds, values = defaultdict(list), defaultdict(list)
    for train, test, window in _windows(days, horizon, by_day, opts):
        windows.append(window)
        retained = {}
        for key in keys:
            info, gains = _fold(key, train, test, retained, window, opts)
            folds[key].append(info)
            # Keep the calendar position even when a window fails.
            values[key].append(gains)
    for key in keys:
        valid = [v for v in values[key] if v is not None]
        failures = sorted({reason for fold in folds[key] for reason in fold["failures"]})
        if calendar_gap:
            failures.append("原判日期缺开市日历")
        if len(valid) < opts["min_folds"]:
            failures.append("完整可比窗口不足")
        # Never hide an incomplete cohort by averaging only successful windows.
        comparable = not failures
        gains = [v[0] for v in valid]
        profile = dict(version=version, group=key[0], name=key[1], horizon=horizon, total=len(rows),
                       observed=sum(_hit(r, key) is not None for r in rows),
                       hits=sum(_hit(r, key) is True for r in rows), eligible=sum(r["eligible"] for r in rows),
                       executable=sum(r["net"] is not None for r in rows), valid_folds=len(valid),
                       positive_folds=sum(v > 0 for v in gains), failures=failures, folds=folds[key],
                       state="可比较" if comparable else "不可判定",
                       gain_pct=_display(mean(gains)) if comparable else None,
                       stress_gain_pct=_display(mean(v[1] for v in valid)) if comparable else None,
                       min_gain_pct=_display(min(gains)) if comparable else None,
                       max_gain_pct=_display(max(gains)) if comparable else None)
        if closed:
            # Descriptive only. The full-period results above still govern
            # candidates. Never replace a failed window with a later success.
            elapsed = [v for v in values[key][:closed] if v is not None]
            ready = len(elapsed) == closed and closed >= opts["min_folds"] and not calendar_gap
            profile["completed"] = dict(
                test_end=windows[closed-1]["test_end"], windows=closed, valid_folds=len(elapsed),
                gain_pct=_display(mean(v[0] for v in elapsed)) if ready else None,
                stress_gain_pct=_display(mean(v[1] for v in elapsed)) if ready else None)
        yield profile


def _icir(values):
    """Unannualized descriptive ratio of frozen daily ICs, not a significance test."""
    with localcontext(Context(prec=34)) as context:
        observations = [Decimal(x) for x in values]
        average = sum(observations) / len(observations)
        deviation = (sum((x-average)**2 for x in observations) / (len(observations)-1)).sqrt()
        ratio = average / deviation if deviation else None
        context.prec = 16
        return dict(mean=str(+average), stdev=str(+deviation), icir=str(+ratio) if ratio is not None else None)


def _stability(version, horizon, days, series, windows, opts, closed):
    """One fixed calendar grid per original out-of-sample period and holding horizon."""
    dates = [d for d in days if windows and d >= windows[0]["test_start"]]
    if closed:
        windows = windows[:closed]
        end = windows[-1]["test_end"]
        deferred = len(dates) - closed * opts["test_days"]
        dates = dates[:closed * opts["test_days"]]
    # Start at the first test decision, never at the first successful result.
    # The next simulated entry is strictly after the preceding exit.
    anchors = dates[::horizon]
    covered_windows = len({i // opts["test_days"] for i in range(0, len(dates), horizon)})
    failures = {reason for w in windows for reason in w["failures"]}
    if series.keys() - set(days):
        failures.add("原判日期缺开市日历")
    if any(min(w["train_n"], w["test_n"]) < opts["min_samples"] for w in windows):
        failures.add("训练或测试窗原入选样本不足")
    if covered_windows < opts["min_folds"]:
        failures.add("不重叠取样覆盖的完整测试窗不足")
    if len(anchors) < 2:
        failures.add("不重叠取样不足两日，无法计算样本标准差")
    result = dict(version=version, horizon=horizon, last_date=max(series), test_start=dates[0] if dates else None,
                  test_days=len(dates), sampled_days=len(anchors), sampled_windows=covered_windows,
                  failures=sorted(failures), measures=[])
    if closed:
        result.update(test_end=end, deferred_days=deferred)
        series = {day: data for day, data in series.items() if day <= end}
    if failures:
        return result
    keys = {key for data in series.values() for key in data}
    for key in sorted(keys):
        names = {data[key][1]["name"] for data in series.values() if key in data}
        definitions = {series[day].get(key, (None,))[0] for day in dates}
        item = dict(name=min(names), net=None, stress=None)
        result["measures"].append(item)
        if None in definitions or len(definitions) != 1 or len(names) != 1:
            item["reason"] = "测试日缺原入选量值或版本口径不同"
            continue
        for field, metric in (("net", "rank_ic"), ("stress", "stress_rank_ic")):
            # Even an unsampled test date must have complete comparable evidence.
            if all(series[d][key][1][metric] is not None for d in dates):
                item[field] = _icir([series[d][key][1][metric] for d in anchors])
    return result


def _candidate_summary(version, horizon, days, samples, windows, opts, closed):
    """Reuse the original eligibility, costs, date grid and maturity checks."""
    series, market, daily = {}, {}, []
    for day, rows in sorted(samples.items()):
        packs = [r["candidate"] for r in rows]
        aligned = all(packs) and len({(p["batch"], r["as_of"]) for p, r in zip(packs, rows)}) == 1
        projected = [dict(r, measurements=p["values"] if p else [],
                          basis=p["basis"] if aligned else None) for p, r in zip(packs, rows)]
        report, series[day] = _daily(version, horizon, day, projected, opts["min_samples"])
        daily.append(dict(trade_date=day, coverage=report.get("measurement_coverage", [])))
        if (aligned and report["stress_pct"] is not None
                and all(p["market"] == packs[0]["market"] for p in packs)):
            market[day] = ({m["key"]: m for m in packs[0]["market"]}, report)
    result = _stability(version, horizon, days, series, windows, opts, closed)
    result.update(daily=daily, market=[])
    if result["failures"]:
        return result
    dates = [d for d in days if d >= result["test_start"]][:result["test_days"]]
    anchors = dates[::horizon]
    if not market.keys() >= set(dates) or len(anchors) < opts["min_samples"]:
        result["market_missing"] = "缺可比批次、成本或独立取样日不足"
        return result
    # The market is one observation per session, never one per security.
    for key in sorted(market[dates[0]][0]):
        items = [market[d][0].get(key) for d in dates]
        item = dict(name=items[0]["name"], net=None, stress=None)
        result["market"].append(item)
        if (all(m and m["value"] is not None for m in items)
                and len({(m["version"], m["name"], m["unit"]) for m in items}) == 1):
            ranks = _ranks([_value(m["value"]) for m in items[::horizon]])
            for field in ("net", "stress"):
                item[field] = _rank_ic(ranks, _ranks([_value(market[d][1][field+"_pct"]) for d in anchors]))
    return result


def _regime_summary(version, horizon, samples, days, windows, opts, closed):
    """Slice the original calendar, never concatenate nonconsecutive regime days."""
    labels = {d: rows[0]["regime"] if len({r["batch"] for r in rows}) == 1 else "同日多批"
              for d, rows in samples.items()}
    positions = {day: i for i, day in enumerate(days)}
    grid = set(days[opts["train_days"]+horizon::horizon])
    elapsed = windows if closed is None else windows[:closed]
    result = dict(version=version, horizon=horizon, windows=len(elapsed),
                  test_end=elapsed[-1]["test_end"] if elapsed else None, groups=[])
    calendar_gap = not samples.keys() <= positions.keys()
    splits = []
    for w in elapsed:
        left = days[positions[w["train_start"]]:positions[w["train_end"]]+1]
        right = days[positions[w["test_start"]]:positions[w["test_end"]]+1]
        splits.append((w, left, right))
    # An unclassified test anchor could belong to any stratum. It must
    # never vanish just because there are no other such dates in its fold.
    unclassified = any(d in grid and labels.get(d) not in _REGIMES
                       for _, _, right in splits for d in right)
    for name in (*_REGIMES, "缺证", "同日多批"):
        subset = {day: samples[day] for day in sorted(labels) if labels[day] == name}
        rows = [r for group in subset.values() for r in group]
        counts = Counter(r["execution"] for r in rows)
        group = dict(name=name, total=len(rows), days=len(subset), eligible=sum(r["eligible"] for r in rows),
                     executable=sum(r["net"] is not None for r in rows), blocked=counts["blocked"],
                     pending=sum(r["state"] == "pending" for r in rows),
                     unknown=sum(r["state"] == "unknown" for r in rows),
                     delisted=sum(r["delisted"] for r in rows), invalidated=sum(r["invalidated"] for r in rows),
                     sampled_days=0, folds=0, factors=[])
        result["groups"].append(group)
        if not rows or name not in _REGIMES:
            continue
        keys = sorted({k for r in rows for k in r["features"]}, key=lambda k: (k[0] != "原规则", k))
        errors, scores = defaultdict(set), defaultdict(list)
        hits, controls, missing = Counter(), Counter(), Counter()
        for window, left, right in splits:
            selected = [d for d in right if d in grid and d in subset]
            if not selected:
                continue
            group["sampled_days"] += len(selected)
            group["folds"] += 1
            # The global test grid never restarts on a new fold or a failure.
            # Anchor the training grid at its last permitted decision.
            train = [r for d in left[::-horizon] for r in subset.get(d, ()) if r["eligible"]]
            test = [r for d in selected for r in subset[d] if r["eligible"]]
            failures = list(window["failures"])
            if any(labels.get(d) in ("同日多批", "缺证") for d in left+right):
                failures.append("原窗口含多批冲突或环境缺证")
            if any(not any(r["eligible"] for r in subset[d]) for d in selected):
                failures.append("取样日无原入选")
            retained = {}
            for key in keys:
                detail, gain = _fold(key, train, test, retained, dict(window, failures=failures), opts)
                hits[key] += detail["hits"]
                controls[key] += sum(_hit(r, key) is False for r in test)
                missing[key] += sum(_hit(r, key) is None for r in test)
                errors[key].update(detail["failures"])
                if detail["duplicate_of"]:
                    errors[key].add("重复依据 · " + detail["duplicate_of"])
                if gain is not None:
                    scores[key].append((*gain, _value(detail["net_pct"]), _value(detail["without_pct"])))
        for key in keys:
            good = scores[key]
            if len(good) < opts["min_folds"]:
                errors[key].add("同环境完整可比窗口不足")
            if unclassified:
                errors[key].add("测试取样日缺唯一原判环境")
            if calendar_gap:
                errors[key].add("原判日期缺开市日历")
            item = dict(group=key[0], name=key[1], hits=hits[key], controls=controls[key], missing=missing[key],
                        valid=len(good), failures=sorted(errors[key]), gain=None)
            group["factors"].append(item)
            if errors[key]:
                continue
            gains = [v[0] for v in good]
            item.update(gain=_display(mean(gains)), stress_gain=_display(mean(v[1] for v in good)),
                        positive=sum(v > 0 for v in gains), worst=_display(min(gains)), best=_display(max(gains)),
                        net=_display(mean(v[2] for v in good)),
                        control=_display(mean(v[3] for v in good)))
    return result


def evaluate_factors(runs, outcomes, spec, candidate_report=None, regime_report=None, *, legacy_windows=False):
    """Compare frozen predicates with equal-weight executable original selections only."""
    try:
        opts = _settings(spec)
        days, groups, digest = _join(runs, outcomes, spec)
        # A closing report includes today's decisions, so its final holding
        # periods cannot have expired. Fix the diagnostic boundary solely
        # from the calendar, before looking at any returns or failed labels.
        closing = (spec["mode"] == "daily" and days
                   and days[-1] == spec["end_date"] == max(spec["calendar"]["days"]))
        daily, factors, summaries = [], [], []
        for (version, horizon), samples in sorted(groups.items()):
            series, windows = {}, []
            # One holding period purges training, another matures the test.
            closed = max(0, len(days)-opts["train_days"]-2*horizon) // opts["test_days"] if closing else 0
            candidate_closed = closed
            if legacy_windows:
                closed = 0
            for day, rows in sorted(samples.items()):
                report, series[day] = _daily(version, horizon, day, rows, opts["min_samples"])
                daily.append(report)
            factors.extend(_profiles(version, horizon, samples, days, opts, windows, closed))
            if regime_report is not None:
                regime_report.append(_regime_summary(version, horizon, samples, days, windows, opts,
                                                      candidate_closed if closing else None))
            if candidate_report is not None and any(r["candidate"] for rows in samples.values() for r in rows):
                candidate_report.append(_candidate_summary(version, horizon, days, samples, windows, opts, candidate_closed))
            if any(series.values()):
                summaries.append(_stability(version, horizon, days, series, windows, opts, closed))
        result = dict(version=VERSION, baseline=opts["baseline"], digest=digest, weights_changed=False,
                      promoted=False, daily=daily, factors=factors)
        if summaries:
            result.update(measurement_stability=summaries, digest=_fingerprint([digest, "ICIR-1.0.0"]))
        if any("completed" in f for f in factors) or any("test_end" in s for s in summaries):
            result.update(window_basis="close-1.0.0", digest=_fingerprint([result["digest"], "close-1.0.0"]))
        return result
    except (KeyError, TypeError, AttributeError, InvalidOperation, OverflowError, RecursionError) as exc:
        raise ValueError("评价配置、标签或原规则证据无效") from exc
