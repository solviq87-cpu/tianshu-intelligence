"""Offline, from-scratch sufficient statistics for the two research projections.

V6_BO at 9afcee50a5de318aa48b6bfa10e152120ec534f1
learnall.js 135–365, 439–465, 657–689
ztpre.js 115–200, 354–369 and _fit_ztpre_calib.js 15–132, 168–175
analysis.js 144–149. The calibrated corpus uses the 0.3 point close test,
not the separate uncalibrated batch updater's 0.5 point near-limit test.

Only for independently authorised, complete point-in-time runs. Does not load,
save, publish, amend or enable a model. The caller verifies permission to train.
"""

from bisect import bisect_right
from collections import defaultdict
from datetime import date
from fractions import Fraction
from itertools import combinations
from math import log
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, STOCK, normalized_id
from .daily_patterns import _bars, _near_limit
from .frontier import (_AXES, _SCAN, _SHAPE, _bins, _check, _compile, _fixed,
                       _mean, _odds, _probability, _run)
from .pipeline import _scheduled_closure
from .pool_archive import _previous


def _histories(runs, cutoff):
    histories = defaultdict(list)
    last_day = mode = None
    for run in runs:
        day = run["trade_date"]
        here = parse_timestamp(run["as_of"])
        verified = parse_timestamp(run.get("verified_at", run["as_of"]))
        close = parse_timestamp(day + "T15:00:00+08:00")
        _check(not _scheduled_closure(date.fromisoformat(day)) and close <= here <= verified <= cutoff
               and here.astimezone(CHINA).date().isoformat() == day
               and (not last_day or last_day == _previous(day)), "训练日线乱序、中断或晚于训练时刻")
        mode = mode or run["mode"]
        _check(mode == run["mode"] and mode in ("synthetic", "daily", "historical"), "训练用途不符")
        if mode != "synthetic":
            normalized_id(run.get("authorization_ref"))
        normalized_id(run["batch_id"])
        breadth = run.get("breadth") or {}
        rows = run["rows"]
        _check(rows and breadth.get("universe_size") == breadth.get("qualified_observed") == len(rows),
               "训练名册须逐日与原范围核对")
        seen = set()
        for row in rows:
            entity = row["entity_id"]
            _check(STOCK.fullmatch(entity) and entity not in seen, "训练证券身份重复或无效")
            seen.add(entity)
            normalized_id(row["name"])
            bar = row.get("bar") or {}
            for evidence in (bar, row):
                if "received_time" in evidence:
                    _check(parse_timestamp(evidence["received_time"]) <= verified, "回包晚于当次核验")
                if "source_time" in evidence:
                    _check(close <= parse_timestamp(evidence["source_time"]) <= here, "源时刻不符")
            raw = dict(bar, trade_date=day, entity_id=entity, amount=row.get("amount"), prior=row["prior"])
            series = _bars([raw], row, day, here)
            _check(series and all(series[0][k] for k in ("amount", "volume", "limit_pct", "prior")),
                   "训练缺不复权价格、真实量额或适用涨跌幅限制")
            value = series[0]
            prior = histories[entity]
            if prior:
                _check(prior[-1]["name"] == row["name"], "训练证券名称变化，身份延续待核")
                _check(prior[-1]["trade_date"] == last_day and prior[-1]["close"] == value["prior"],
                       "训练个股日线有缺口或价格口径中断")
            prior.append(value | {"name": row["name"], "as_of": run["as_of"]})
        last_day = day
    _check(bool(histories), "没有可核对的训练批次")
    return histories


def _warm_scan(window):
    """Version 3 trains from index one. Only the first 2–24 bars use these
    shorter, explicit initial windows. Gaps and missing inputs are rejected above.
    """
    c, v = ([float(row[k]) for row in window] for k in ("close", "volume"))
    low, high = ([float(row[k]) for row in window] for k in ("low", "high"))
    def position(lo, hi):
        return (c[-1]-lo)/(hi-lo) if hi > lo else .5
    slope = 0
    if len(c) >= 6:
        a, b = _mean(c[-1:-6:-1]), _mean(c[-2:-7:-1])
        slope = (a-b)/b*100
    layers = 0
    if len(c) >= 20:
        m5, m10, m20 = (_mean(c[-n:]) for n in (5, 10, 20))
        layers = int(m5 > m10) + int(m10 > m20)
    lo, hi = min(low[-20:]), max(high[-20:])
    near = _near_limit(window, Fraction(1, 2))
    values = (float(window[-1]["pct"]), v[-1]/_mean(v[-5:]), position(lo, hi), slope,
              _run(c, False), float(window[-1]["amount"])/1e8, position(low[-1], high[-1]),
              (hi-c[-1])/hi*100, (hi-lo)/lo*100, (c[-1]/c[max(0, len(c)-5)]-1)*100,
              sum(near[-20:]), layers, 0, (max(high)-c[-1])/max(high)*100, _run(c, True),
              _mean(v[-5:])/_mean(v[-20:]), sum(near))
    return tuple((i, bisect_right(bounds, float(_fixed(float(values[i])))))
                 for i, (_, bounds) in enumerate(_AXES[_SCAN]))


def _observations(name, histories):
    # Keep numeric code order for numeric keys, preserving the input order
    # within leading-zero codes. This also makes tied interaction ranks stable.
    def order(entity):
        code = entity[-6:]
        return (1, 0) if code.startswith("0") else (0, int(code))

    for entity in sorted(histories, key=order):
        series = histories[entity]
        shape = name == _SHAPE
        if len(series) < (40 if shape else 6):
            continue
        if shape:
            flags = {bool(re.search("ST|退", record["name"])) for record in series}
            _check(len(flags) == 1, "证券风险简称口径变化，不能混入同一次校准")
            if True in flags:
                continue
        for i in range(30 if shape else 1, len(series)-1):
            current, target = series[i:i+2]
            pct, limit = target["pct"], target["limit_pct"]
            if shape:
                if current["close"] <= 2:
                    continue
                bins = _bins(name, series[:i+1])
                outcome = (int(pct >= limit-Fraction(3, 10)),)
            else:
                window = series[max(0, i-59):i+1]
                bins = _warm_scan(window) if len(window) < 25 else _bins(name, window)
                high_return = 100 * (target["high"]/current["close"] - 1)
                outcome = (int(max(pct, high_return) >= limit-Fraction(1, 2)), int(pct >= 3))
            yield entity, bins, outcome, current["as_of"], target["as_of"]


def _accumulate(counts, bins, event):
    for width in (1, 2):
        for key in combinations(bins, width):
            row = counts.setdefault(key, [0] * (1 + len(event)))
            row[0] += 1
            for label, value in enumerate(event, start=1):
                row[label] += value


def _interaction_set(table, baseline):
    ranked = []
    effects = {key[0]: _odds(v[1]/v[0], .001)-baseline
               for key, v in table.items() if len(key) == 1}
    for key, (n, successes) in table.items():
        if len(key) != 2 or n < 500:
            continue
        excess = _odds(successes/n, .001)-baseline-effects[key[0]]-effects[key[1]]
        if abs(excess) >= .25:
            ranked.append((abs(float(_fixed(excess, 3))) * log(n), key))
    ranked.sort(key=lambda item: -item[0])
    return effects, [key for _, key in ranked[:40]]


def _fit(samples, table):
    """Fit only on codes outside the held-out fifth. No outcome is fabricated."""
    size = len(samples)
    positives = sum(value for _, value in samples)
    _check(size and positives, "形态校准训练分区没有可核验的封板基线")
    intercept = _odds(positives/size, .001)
    weights, keys = _interaction_set(table, intercept)
    features = {p: w * min(1, table[p,][0]/400) for p, w in weights.items() if table[p,][0] >= 30}
    inputs = [sum(features.get(point, 0.) for point in bins) for bins, _ in samples]
    outcomes = [value for _, value in samples]
    columns = [[i for i, (bins, _) in enumerate(samples) if bins[a[0]] == a and bins[b[0]] == b]
               for a, b in keys]
    scale = .4
    coefficients = [0.] * len(keys)
    correction = [0.] * size
    for iteration in range(60):
        step = .5 / (1 + .12*iteration)
        residual = [_probability(intercept + scale*x + offset) - outcome
                    for x, offset, outcome in zip(inputs, correction, outcomes)]
        intercept -= step * (sum(residual)/size)
        scale -= step * (sum(r*x for r, x in zip(residual, inputs))/size + .0001*scale)
        for k, indexes in enumerate(columns):
            adjust = -step * (sum(residual[i] for i in indexes)/size + .0001*coefficients[k])
            coefficients[k] += adjust
            if abs(adjust) >= 1e-7:
                for index in indexes:
                    correction[index] += adjust
    pairs = [dict(bins=list(map(list, key)), coefficient=_fixed(c, 3))
             for key, c in zip(keys, coefficients) if abs(c) > .05]
    return dict(intercept=_fixed(intercept, 4), scale=_fixed(scale, 4), pairs=pairs)


def train_frontier(runs, *, trained_at, training_ref, targets=(_SCAN, _SHAPE)):
    """Return the models part of a new v0 packet, not a score or authorization.

    The caller supplies the actual training time and evidence index. Inputs
    must be complete, licensed, verified daily batches in ascending order.
    """
    normalized_id(training_ref)
    cutoff = parse_timestamp(trained_at)
    _check(isinstance(targets, (tuple, list)) and targets and len(set(targets)) == len(targets)
           and set(targets) <= _AXES.keys(), "训练目标不符")
    histories = _histories(runs, cutoff)
    models = {}
    for name in targets:
        shape = name == _SHAPE
        totals = [0, 0] if shape else [0, 0, 0]
        table, fitting, samples = {}, {}, []
        latest = None
        for entity, bins, outcome, x, y in _observations(name, histories):
            totals[0] += 1
            for column, hit in enumerate(outcome, start=1):
                totals[column] += hit
            _accumulate(table, bins, outcome)
            if latest is None or parse_timestamp(y) > parse_timestamp(latest[1]):
                latest = x, y
            if shape and int(entity[-6:]) % 5:
                _accumulate(fitting, bins, outcome)
                samples.append((bins, outcome[0]))
        _check(latest and totals[1], name + "没有足量历史或有效目标基线")
        model = dict(version=1 if shape else 3, training_ref=training_ref, trained_at=trained_at,
                     features_through=latest[0], labels_through=latest[1], totals=totals,
                     cells=[dict(bins=list(map(list, key)), counts=counts) for key, counts in table.items()],
                     calibration=_fit(samples, fitting) if shape else None)
        _compile(name, model, cutoff)
        models[name] = model
    return models
