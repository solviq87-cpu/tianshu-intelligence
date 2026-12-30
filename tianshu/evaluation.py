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
    for run in runs:
        day = run["trade_date"]
        if run["mode"] != spec["mode"] or not spec["start_date"] <= day <= spec["end_date"]:
            continue
        as_of = parse_timestamp(run["as_of"])
        _check(as_of.astimezone(CHINA).date().isoformat() == day, "判定时间与交易日不符")
        for row in run["rows"]:
            signal = row["signal_id"]
            _check(signal not in originals, "原判信号重复")
            originals[signal] = (day, run["version"], as_of, row, _features(row))
            stamps.append([signal, row["snapshot_id"], run["version"], run["as_of"], row["status"],
                           row.get("rules", []), row.get("patterns", [])])
            if row.get("research_values"):
                stamps[-1].append(row["research_values"])
    seen, groups = set(), defaultdict(lambda: defaultdict(list))
    labels = sorted(outcomes["rows"], key=lambda s: (s["signal_id"], s["horizon"]))
    for result in labels:
        signal, horizon = result["signal_id"], result["horizon"]
        day, version, as_of, row, features = originals[signal]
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
            measurements=row.get("research_values", []),
            eligible=row["status"] == "eligible", net=net, stress=stress, state=state))
    _check(len(seen) == len(originals) * len(horizons), "后验遗漏原信号或持有期")
    dates = [day for day in days if spec["start_date"] <= day <= spec["end_date"]]
    return dates, groups, _fingerprint([VERSION, spec, sorted(stamps), labels, days])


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
    # Coverage only. A signed continuous value is neither a hit nor an
    # orientation, and missing values remain in the full cohort denominator.
    coverage = {}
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
    if coverage:
        result["measurement_coverage"] = list(coverage.values())
    return result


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


def _profiles(version, horizon, by_day, days, opts):
    rows = [r for samples in by_day.values() for r in samples]
    keys = sorted({key for r in rows for key in r["features"]}, key=lambda k: (k[0] != "原规则", k))
    folds, values = defaultdict(list), defaultdict(list)
    for train, test, window in _windows(days, horizon, by_day, opts):
        retained = {}
        for key in keys:
            info, gains = _fold(key, train, test, retained, window, opts)
            folds[key].append(info)
            if gains is not None:
                values[key].append(gains)
    for key in keys:
        valid = values[key]
        failures = sorted({reason for fold in folds[key] for reason in fold["failures"]})
        if by_day.keys() - set(days):
            failures.append("原判日期缺开市日历")
        if len(valid) < opts["min_folds"]:
            failures.append("完整可比窗口不足")
        # Never hide an incomplete cohort by averaging only successful windows.
        comparable = not failures
        gains = [v[0] for v in valid]
        yield dict(version=version, group=key[0], name=key[1], horizon=horizon, total=len(rows),
                   observed=sum(_hit(r, key) is not None for r in rows),
                   hits=sum(_hit(r, key) is True for r in rows), eligible=sum(r["eligible"] for r in rows),
                   executable=sum(r["net"] is not None for r in rows), valid_folds=len(valid),
                   positive_folds=sum(v > 0 for v in gains), failures=failures, folds=folds[key],
                   state="可比较" if comparable else "不可判定",
                   gain_pct=_display(mean(gains)) if comparable else None,
                   stress_gain_pct=_display(mean(v[1] for v in valid)) if comparable else None,
                   min_gain_pct=_display(min(gains)) if comparable else None,
                   max_gain_pct=_display(max(gains)) if comparable else None)


def evaluate_factors(runs, outcomes, spec):
    """Compare frozen predicates with equal-weight executable original selections only."""
    try:
        opts = _settings(spec)
        days, groups, digest = _join(runs, outcomes, spec)
        daily, factors = [], []
        for (version, horizon), samples in sorted(groups.items()):
            daily.extend(_daily(version, horizon, day, rows, opts["min_samples"])
                         for day, rows in sorted(samples.items()))
            factors.extend(_profiles(version, horizon, samples, days, opts))
        return dict(version=VERSION, baseline=opts["baseline"], digest=digest, weights_changed=False,
                    promoted=False, daily=daily, factors=factors)
    except (KeyError, TypeError, AttributeError, InvalidOperation, OverflowError, RecursionError) as exc:
        raise ValueError("评价配置、标签或原规则证据无效") from exc
