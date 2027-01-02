"""Research-only temporal accounting. No scores, promotion or order interfaces."""
import json
import os
from collections import defaultdict
from datetime import date, datetime, timezone, timedelta
from math import comb, isfinite
from statistics import fmean, stdev

ALIASES = {"GT139": "WQ6", "TA_TYPPRICE": "GT126"}
CHECKS = ("point_in_time", "delistings", "suspensions", "adjustments",
          "execution_limits", "fees", "same_universe", "frozen_signals")


def coverage(reviews):
    """Distinct starts and strictly disjoint closed intervals across all stocks."""
    groups = defaultdict(lambda: defaultdict(set))
    for review in reviews:
        for f in review["followup"]:
            if f.get("state") == "日期已对齐":
                groups[f["bars"]][review["day"]].add(f["end"])
    out = []
    for horizon in (1, 5, 10):
        days = groups[horizon]
        last = ""
        count = 0
        for start in sorted(days):
            if start > last:
                count += 1
                last = max(days[start])
        out.append(dict(bars=horizon, dates=len(days), disjoint=count))
    return out


def evidence(values):
    unique = {}
    for source, value in values.items():
        key = ALIASES.get(source, source)
        if unique.setdefault(key, value) != value:
            raise ValueError("同义公式结果冲突")
    return len(unique)


def _day(s):
    if date.fromisoformat(s).isoformat() != s:
        raise ValueError("日期格式错误")
    return s


def _evaluate(plan, rows, attempts):
    calendar = plan["calendar"]
    pos = {d: i for i, d in enumerate(calendar)}
    bounds = [calendar[0], plan["validation"], plan["holdout"]]
    intervals = defaultdict(list)
    seen = set()
    purged = 0
    for r in rows:
        a, b = r["day"], r["end"]
        if pos[b]-pos[a] != plan["bars"] or (a, r["code"]) in seen:
            raise ValueError("期限错误或重复证券")
        seen.add((a, r["code"]))
        phase = sum(a >= d for d in bounds)-1
        if phase < 2 and b >= bounds[phase+1]:
            purged += 1
            continue
        if any(r.get(k) is not True for k in CHECKS):
            raise ValueError("缺交易或时点证据")
        if r["baseline"] != plan["baseline"] or r["formula"] != plan["formula"] or r["params"] != plan["params"]:
            raise ValueError("冻结定义不一致")
        x, y, cost, ref = (r[k] for k in ("gross", "base_gross", "cost", "base_cost"))
        if not all(type(v) in (float, int) and isfinite(v) for v in (x, y, cost, ref)) or min(cost, ref) < 0:
            raise ValueError("收益或费用无效")
        intervals[phase, a, b].append((x-cost)-(y-ref))
    if {a for a, _ in seen} != set(calendar[:-plan["bars"]]):
        raise ValueError("缺少交易日，禁止选择性提交")
    result = dict(research_only=True, purged=purged, attempts=attempts)
    for phase, name in enumerate(("train", "validation", "holdout")):
        last, gains, dates = "", [], 0
        for (part, a, b), values in sorted(intervals.items()):
            if part != phase:
                continue
            dates += 1
            if a > last:
                gains.append(fmean(values))
                last = b
        if not gains:
            raise ValueError("缺完整分段")
        result[name] = dict(dates=dates, disjoint=len(gains), net_gain=fmean(gains),
                            volatility=stdev(gains) if len(gains)>1 else None,
                            positive=sum(g > 0 for g in gains))
    # Sequential alpha spending 1/(i*(i+1)). One-sided paired sign diagnostic only. Disjoint dates do not prove independence.
    n = sum(g != 0 for g in gains)
    wins = result["holdout"]["positive"]
    result["adjusted_sign_p"] = min(1., attempts*(attempts+1)*sum(comb(n, k) for k in range(wins, n+1))/2**n) if n else None
    return result


def attempt(journal, plan, read_rows=None):
    """Register before future data exist. Consume once, before loading any returns.

    Single owner-local append-only research journal shared by all formula families.
    The callback supplies audited paired returns in identical units for every day.
    """
    import fcntl
    with open(journal, "a+", encoding="utf8") as log:
        fcntl.flock(log, fcntl.LOCK_EX)
        log.seek(0)
        events = [json.loads(line) for line in log]
        now = datetime.now(timezone(timedelta(hours=8)))
        today = now.date().isoformat()

        def record(kind, **data):
            log.write(json.dumps(dict(event=kind, at=now.isoformat(), **data), allow_nan=False)+"\n")
            log.flush()
            os.fsync(log.fileno())

        if read_rows is None:
            i = len(events)+1
            record("attempt", id=i, plan=plan)
            try:
                days = [_day(d) for d in plan["calendar"]]
                if (days != sorted(set(days)) or not days[0] < plan["validation"] < plan["holdout"]
                        or not {plan["validation"], plan["holdout"]} <= set(days)
                        or plan["holdout"] <= today or type(plan["bars"]) is not int or plan["bars"] <= 0
                        or not isinstance(plan["params"], dict) or not plan["formula"] or not plan["baseline"]
                        or plan["metric"] != "equal_day_paired_net" or not plan["universe"]
                        or not plan["cost_model"] or not plan["version"]):
                    raise ValueError("冻结条件不足或留出段已可见")
            except Exception:
                record("failed", id=i)
                raise
            record("frozen", id=i)
            return i
        i = plan
        states = [e for e in events if e["id"] == i]
        if [e["event"] for e in states] != ["attempt", "frozen"]:
            raise ValueError("未冻结或已经使用")
        spec = states[0]["plan"]
        if today <= spec["calendar"][-1]:
            raise ValueError("留出段未成熟")
        record("consumed", id=i)
        try:
            result = _evaluate(spec, read_rows(), sum(e["event"] == "attempt" for e in events))
            record("result", id=i, result=result)
            return result
        except Exception as exc:
            record("failed", id=i, reason=type(exc).__name__)
            raise
