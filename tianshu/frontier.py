"""Point-in-time research projections using verified aggregate training counts.

Independent mathematical implementation reviewed against V6_BO at
9afcee50a5de318aa48b6bfa10e152120ec534f1
* learnall.js 45–110, 135–365, 439–467, 525–583, 635–644
* ztpre.js 34–185, 187–200, 242–280, 354–403
* server.js 2985–3047, 3424–3494, 22417–22469

The caller checks the licence and binds the v0 envelope. No model is loaded
from disk. No estimate can bypass a risk review or create another signal.
"""

from bisect import bisect_right
from collections import defaultdict
from decimal import Context, Decimal, ROUND_HALF_UP
from fractions import Fraction
from itertools import combinations, takewhile
from math import exp, isfinite, log
import re

from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import CHINA, normalized_id
from .daily_patterns import _bars, _near_limit
from .pool_filters import scan_order


FRONTIER_FIELDS = ("universe", "models")
_SCAN, _SHAPE = "全市场扫描", "形态前沿"
# Cut points, lower bound inclusive. Axis order is part of each model version.
_AXES = {
    _SCAN: (
        ("当日涨幅", (-5, -3, 0, 3, 5, 9.5)), ("当日量比", (.8, 1.2, 2, 3.5)),
        ("区间位置", (.2, .4, .6, .8)), ("五日均线斜率", (-1, -.2, .2, 1)),
        ("连续不跌", (1, 2, 3)), ("成交额（亿）", (1, 3, 10, 30)),
        ("收盘位置", (.3, .6, .85)), ("距短期高点", (3, 8, 15)),
        ("区间振幅", (25, 40, 60)), ("五日动能", (-3, 0, 3, 8)),
        ("近二十日接近涨停次数", (1, 2)), ("均线排列", (1, 2)),
        ("二十日均线斜率", (-.5, .3)), ("距六十日高点", (5, 15, 30)),
        ("连续上涨", (1, 2, 3)), ("均量比", (.8, 1.2, 2)),
        ("近六十日接近涨停次数", (1, 3)),
    ),
    _SHAPE: (
        ("连续上涨", (1, 2, 3)), ("五日涨幅", (-3, 0, 3, 8)),
        ("均量比", (.7, .9, 1.1, 1.6)), ("距短期高点", (3, 10, 20)),
        ("均线排列", (1, 2)), ("KDJ", (1, 2, 3)), ("MACD", (1, 2)),
        ("分型", (0, 1)), ("五日平均振幅", (2, 4, 7)),
        ("平台整理", (1,)), ("接近前高", (1,)),
    ),
}


def _check(ok, reason="模型统计不完整或不一致"):
    if not ok:
        raise ValueError(reason)


def _keys(obj, fields):
    _check(isinstance(obj, dict) and obj.keys() == set(fields.split()), "模型证据字段不符")


def _index(name, bins):
    axes = _AXES[name]
    _check(isinstance(bins, list) and 1 <= len(bins) <= 2)
    key = []
    for pair in bins:
        _check(isinstance(pair, list) and len(pair) == 2 and all(type(v) is int for v in pair))
        i, bucket = pair
        _check(0 <= i < len(axes) and 0 <= bucket <= len(axes[i][1]) and (not key or i > key[-1][0]))
        key.append((i, bucket))
    return tuple(key)


def _counts(values, width):
    _check(isinstance(values, list) and len(values) == width
           and all(type(v) is int and 0 <= v < 2**53 for v in values)
           and values[0] > 0 and max(values) <= values[0])
    return tuple(values)


def _statistics(name, model):
    """Each pair partition must reproduce both one-way margins for every label."""
    width = 3 if name == _SCAN else 2
    total = _counts(model["totals"], width)
    _check(isinstance(model["cells"], list))
    cells = {}
    sums = defaultdict(lambda: [0] * width)
    for cell in model["cells"]:
        _keys(cell, "bins counts")
        key = _index(name, cell["bins"])
        _check(key not in cells, "同一模型分档重复")
        values = cells[key] = _counts(cell["counts"], width)
        margins = [key[0][0]] if len(key) == 1 else [(key[0], key[1][0]), (key[1], key[0][0])]
        for margin in margins:
            for column, value in enumerate(values):
                sums[margin][column] += value
    axes = range(len(_AXES[name]))
    for axis in axes:
        _check(tuple(sums[axis]) == total)
    for key, values in cells.items():
        if len(key) == 1:
            for other in axes:
                if other != key[0][0]:
                    _check(tuple(sums[key[0], other]) == values, "模型组合计数与单维边际不符")
        else:
            _check(all((entry,) in cells for entry in key))
    return total, cells


def _coefficient(x):
    _check(type(x) in (int, Decimal) and Decimal(x).is_finite() and isfinite(float(x)), "标定系数无效")
    return float(x)


def _compile(name, model, source):
    from .pool_archive import _previous

    _keys(model, "version features_through labels_through trained_at training_ref totals cells calibration")
    _check(type(model["version"]) is int and model["version"] == (3 if name == _SCAN else 1), "模型版本不符")
    normalized_id(model["training_ref"])
    x, y, fit = (parse_timestamp(model[k]) for k in ("features_through", "labels_through", "trained_at"))
    x_day, y_day = (t.astimezone(CHINA).date().isoformat() for t in (x, y))
    _check(x_day == _previous(y_day) and x >= parse_timestamp(x_day + "T15:00:00+08:00")
           and parse_timestamp(y_day + "T15:00:00+08:00") <= y <= fit <= source,
           "训练特征、次日标签或模型时点不符")
    total, cells = _statistics(name, model)
    cal = model["calibration"]
    if name == _SCAN:
        _check(cal is None, "全市场原模型不接受外加校准或权重")
        return total, cells, None
    if cal is None:
        return total, cells, None
    _keys(cal, "intercept scale pairs")
    _check(isinstance(cal["pairs"], list))
    effects = {}
    for pair in cal["pairs"]:
        _keys(pair, "bins coefficient")
        key = _index(name, pair["bins"])
        _check(len(key) == 2 and key in cells and key not in effects, "校准交互项缺样本或重复")
        effects[key] = _coefficient(pair["coefficient"])
    return total, cells, (_coefficient(cal["intercept"]), _coefficient(cal["scale"]), effects)


def prepare_frontier(packet, run):
    """Check an already source-authorized packet once per frozen batch."""
    if packet is None:
        return None
    validate_observation(packet)
    p = packet["payload"]
    _check(packet["quality"] == "available" and isinstance(p, dict)
           and p.keys() == {"entity_id", "trade_date", "batch_id", "upstream", "evidence_ref", "known_at",
                            *FRONTIER_FIELDS}
           and p["entity_id"] == packet["entity_id"] == "CN:market:A"
           and p["trade_date"] == run["trade_date"] and p["batch_id"] == run["batch_id"],
           "模型证据未绑定同市场、交易日和批次")
    for key in ("upstream", "evidence_ref"):
        normalized_id(p[key])
    if run["mode"] != "synthetic":
        normalized_id(run.get("authorization_ref"))
    source, receipt = (parse_timestamp(packet[k]) for k in ("source_time", "received_time"))
    cutoff, known = parse_timestamp(run["as_of"]), parse_timestamp(p["known_at"])
    verified = parse_timestamp(run["verified_at"]) if run["mode"] == "historical" and "verified_at" in run else known
    _check(parse_timestamp(run["trade_date"] + "T15:00:00+08:00") <= source <= known <= cutoff
           and receipt <= verified, "模型原件或首次可知时点超出判定范围")
    universe = p["universe"]
    index = {r["entity_id"]: r["signal_id"] for r in run["rows"]}
    _check(isinstance(universe, list) and universe and all(isinstance(k, str) for k in universe)
           and len(universe) == len(set(universe)) == len(index) == len(run["rows"])
           and index.keys() == set(universe) and len(set(index.values())) == len(index), "原扫描顺序或名册不符")
    breadth = run.get("breadth") or {}
    complete = breadth.get("universe_size") == breadth.get("qualified_observed") == len(universe)
    models = p["models"]
    _check(isinstance(models, dict) and models and models.keys() <= _AXES.keys(), "缺适用原模型")
    return dict(ordered=tuple(universe), signals=index, cutoff=cutoff, day=run["trade_date"], complete=complete,
                models={name: _compile(name, model, source) for name, model in models.items()})


def _fixed(value, digits=2):
    return Decimal.from_float(value).quantize(Decimal(1).scaleb(-digits),
                                              context=Context(prec=300, rounding=ROUND_HALF_UP))


def _mean(values):
    return sum(values) / len(values)


def _run(closes, strict):
    return sum(1 for _ in takewhile(lambda d: d > 0 if strict else d >= 0,
                                   (x - y for x, y in zip(closes[::-1], closes[-2::-1]))))


def _oscillators(c, low, high):
    k = d = 50.0
    for i in range(8, len(c)):
        floor, top = min(low[i-8:i+1]), max(high[i-8:i+1])
        if top > floor:
            k = (2/3)*k + (1/3)*((c[i]-floor)/(top-floor)*100)
            d = (2/3)*d + (1/3)*k
    series = c[-81:]
    fast = slow = series[0]
    signal = 0.0
    for close in series[1:]:
        fast = close * (2/13) + fast * (1-2/13)
        slow = close * (2/27) + slow * (1-2/27)
        signal = (fast - slow) * .2 + signal * .8
    diff = fast - slow
    return int(k > d) * (1 + int(k >= 80)), int(diff > signal) + int(min(diff, signal) > 0)


def _fractals(low, high):
    for i in range(-2, -22, -1):
        if high[i] > max(high[i-1], high[i+1]):
            return -1
        if low[i] < min(low[i-1], low[i+1]):
            return 1
    return 0


def _features(name, bars):
    """Validated contiguous daily history only. Never estimate money from volume."""
    c, low, high = ([float(r[k]) for r in bars] for k in ("close", "low", "high"))
    v = [float(r["volume"]) for r in bars[-20:]]
    price = c[-1]
    top, bottom = max(high[-20:]), min(low[-20:])
    m5, m10, m20 = (_mean(c[-n:]) for n in (5, 10, 20))
    layers = int(m5 > m10) + int(m10 > m20)
    ratio = _mean(v[-5:]) / _mean(v)
    retreat = (top-price)/top*100
    rising = _run(c, True)
    if name == _SHAPE:
        kdj, macd = _oscillators(c, low, high)
        move = (price-c[-6])/c[-6]*100
        amplitude = _mean([(h-l)/p*100 for p, h, l in zip(c[-5:], high[-5:], low[-5:])])
        narrow = amplitude <= 3 and ratio <= .95 and abs(move) <= 4
        return (rising, move, ratio, retreat, layers, kdj, macd, _fractals(low, high), amplitude,
                int(narrow), int(price >= top*.995 and retreat <= 1))
    m, prior = _mean(c[-1:-6:-1]), _mean(c[-2:-7:-1])
    high60 = max(high[-60:])
    near = _near_limit(bars[-60:], Fraction(1, 2))
    def position(lo, hi):
        return (price-lo)/(hi-lo) if hi > lo else .5
    return (float(bars[-1]["pct"]), v[-1]/_mean(v[-5:]), position(bottom, top), (m-prior)/prior*100,
            _run(c, False), float(bars[-1]["amount"])/1e8, position(low[-1], high[-1]), retreat,
            (top-bottom)/bottom*100, (price/c[-5]-1)*100, sum(near[-20:]), layers,
            (m20/_mean(c[-25:-5])-1)*100, (high60-price)/high60*100, rising, ratio, sum(near))


def _bins(name, bars):
    features = _features(name, bars)
    def rounded(x):
        return float(_fixed(x)) if name == _SCAN and type(x) is float else x
    return tuple((i, bisect_right(bounds, rounded(features[i]))) for i, (_, bounds) in enumerate(_AXES[name]))


def _odds(x, floor):
    p = min(1 - floor, max(floor, x))
    return log(p/(1-p))


def _probability(x):
    return 1/(1+exp(-x)) if x >= 0 else exp(x)/(1+exp(x))


def _predict_scan(stats, bins, target):
    """Return one target's probability using the original disjoint-pair replacement."""
    total, cells, _ = stats
    base = total[target]/total[0]
    if not base:
        return None
    singles = {}
    for entry in bins:
        cell = cells.get((entry,))
        if cell and cell[0] >= 80:
            n, hits = cell[0], cell[target]
            if not hits:
                return 0.0, base, [(entry,)]
            singles[entry] = log((hits/n)/base) * (n/(n+400))
    if not singles:
        return None
    candidates = []
    for pair in combinations(singles, 2):
        counts = cells.get(pair)
        if not counts or counts[0] < 80:
            continue
        n, hits = counts[0], counts[target]
        if not hits:
            return 0.0, base, [pair]
        weight = log((hits/n)/base) * (n/(n+800))
        change = abs(weight - singles[pair[0]] - singles[pair[1]])
        if change >= .04:
            candidates.append((change, pair, weight))
    occupied, chosen = set(), []
    for _, pair, effect in sorted(candidates, key=lambda x: -x[0]):
        if occupied.isdisjoint(pair):
            occupied.update(pair)
            chosen.append((pair, effect))
            if len(chosen) == 3:
                break
    contributions = [((k,), v) for k, v in singles.items() if k not in occupied] + chosen
    score = _odds(base, .02) + .6 * sum(v for _, v in contributions)
    reasons = sorted(contributions, key=lambda x: -abs(x[1]))
    return _probability(score), base, [key for key, _ in reasons[:4]]


def _predict_shape(stats, bins):
    total, cells, cal = stats
    if not total[1] or cal is None:
        return None
    base = total[1]/total[0]
    intercept, scale, effects = cal
    contribution, reasons = 0.0, []
    for entry in bins:
        cell = cells.get((entry,))
        if cell and cell[0] >= 30:
            rate = cell[1]/cell[0]
            contribution += min(1, cell[0]/400) * (_odds(rate, .001)-_odds(base, .001))
            reasons.append((_fixed(rate*100, 1), (entry,)))
    score = intercept + scale * contribution
    pairs = []
    for pair, coefficient in effects.items():
        if all(point in bins for point in pair):
            score += coefficient
            if coefficient > 0:
                pairs.append(pair)
    _check(isfinite(score), "模型校准结果无效")
    probability = min(.95, max(.002, _probability(score)))
    ordered = pairs + [k for _, k in sorted(reasons, key=lambda x: -x[0])]
    return probability, base, ordered[:3]


def _result(name, stats, bars, preliminary):
    def skip(reason, state="missing"):
        return dict(state=state, reasons=[reason])

    if name == _SCAN and preliminary["hit"] is not True:
        return dict(state="missing" if preliminary["hit"] is None else "excluded",
                    reasons=preliminary["reasons"])
    required = 40 if name == _SHAPE else 25
    if len(bars) < required or not bars[-1]["limit_pct"] or bars[-1]["pct"] is None:
        return skip(f"缺 {required} 根日线、参考前收或适用限幅")
    if bars[-1]["close"] < 2 or _near_limit(bars[-1:], Fraction(1, 2))[0]:
        # Four consecutive near-limit closes also fail this last-bar condition.
        return skip("原收盘价或接近涨停排除条件成立", "excluded")
    if not all(b["volume"] for b in bars[-20:]):
        return skip("缺二十日成交股数，不补量能")
    if name == _SCAN and (not bars[-1]["amount"]
                          or any(not b["limit_pct"] or b["pct"] is None for b in bars[-60:])):
        return skip("缺实测成交额或历史适用限幅与前收")
    bins = _bins(name, bars)
    extra = {}
    if name == _SCAN:
        model = _predict_scan(stats, bins, 1)
        secondary = _predict_scan(stats, bins, 2)
        extra["up3_pct"] = str(_fixed(secondary[0]*100, 1)) if secondary else None
        if not model:
            return skip("目标统计无有效基线或足量分档，不能以另一预测补零") | extra
        target = "次日触及或收盘接近涨停"
    else:
        model = _predict_shape(stats, bins)
        if not model:
            return skip("缺有效封板基线或原校准证据，不采用未校准推断")
        target = "次日收盘接近涨停"
    p, base, terms = model
    rate, baseline = p*100, base*100
    digits = 1 if name == _SCAN else 2
    display = str(_fixed(rate, 1))
    lift = str(_fixed(rate-baseline, digits))
    why = [f"{target}模型 {display}%，对训练基线差额 {lift} 个百分点"]
    why.extend(" × ".join(f"{_AXES[name][d][0]}第 {b+1} 档" for d, b in key) for key in terms)
    return dict(state="calculated", probability=str(p), base_rate=str(base), predicted_pct=display,
                lift_pp=lift, reasons=why, **extra)


def frontier_row(ctx, row, history, scan):
    """Reuse the existing full-scan prefilter computed on this frozen row."""
    from .pool_archive import _previous

    _check(ctx["signals"].get(row["entity_id"]) == row["signal_id"], "原模型信号身份不符")
    bars = _bars(history or [], row, ctx["day"], ctx["cutoff"])
    _check(all(earlier["trade_date"] == _previous(later["trade_date"])
               and later["prior"] == earlier["close"] for earlier, later in zip(bars, bars[1:])),
           "原模型时序或参考价不连续")
    result = {}
    for name, stats in ctx["models"].items():
        if re.search(r"^S|^\*ST|退", row["name"], re.I):
            result[name] = dict(state="excluded", reasons=["简称触发原排除条件"])
        else:
            result[name] = _result(name, stats, bars, scan)
    return result


def frontier_pools(ctx, run, details, pools):
    """Publish no ranked list until the original universe and all decisions reconcile."""
    if ctx is None:
        return pools
    from .pools import _member

    rows = {r["entity_id"]: r for r in run["rows"]}
    records = {item["signal_id"]: item for item in details}
    _check(len(records) == len(details) == len(rows) and ctx["signals"].keys() == rows.keys()
           and all(rows[e]["signal_id"] == signal and records[signal]["snapshot_id"] == rows[e]["snapshot_id"]
                   for e, signal in ctx["signals"].items()), "原模型分项未与同股同批信号对齐")
    result = []
    for pool in pools:
        name = pool["name"]
        if name not in ctx["models"]:
            result.append(pool)
            continue
        missing = 0
        candidates = {}
        for entity in ctx["ordered"]:
            row = rows[entity]
            signal = row["signal_id"]
            decision = records[signal]["frontier"][name]
            if decision["state"] == "calculated":
                candidates[signal] = decision | {"signal_id": signal, "row": row}
            elif decision["state"] != "excluded":
                missing += 1
        if not ctx["complete"] or missing:
            result.append(dict(name=name, members=[], state="missing", missing=missing if ctx["complete"] else len(rows),
                               reason="逐股证据不全，未排名" if ctx["complete"] else "名册与全市场合格分母未对齐，未排名"))
            continue
        if name == _SCAN:
            order = scan_order(candidates.values())[:30]
        else:
            order = sorted(candidates, key=lambda key: (-Decimal(candidates[key]["lift_pp"]),
                                                        -Decimal(candidates[key]["predicted_pct"])))[:20]
        members = []
        for signal in order:
            entry = candidates[signal]
            members.append(_member(entry["row"], entry["reasons"]) | {"formal": False})
        result.append(dict(name=name, state="ready", members=members, missing=0,
                           reason="原模型按提升值和目标概率排序，仅供研究，风险和正式资格沿用原判定"))
    return result
