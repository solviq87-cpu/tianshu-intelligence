"""Research-only temporal accounting. No scores, promotion or order interfaces."""
import json
import os
from collections import defaultdict
from datetime import date, datetime, timezone, timedelta
from math import comb, isfinite, isclose
from statistics import fmean, stdev

ALIASES = {"GT38": "WQ23", "GT139": "WQ6", "TA_TYPPRICE": "GT126"}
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
        if source in ("TA_ROC","TA_ROCP","TA_ROCR","TA_ROCR100"):
            # These are affine representations of the same 10-bar ratio.
            ratio = value/100 if source in ("TA_ROC","TA_ROCR100") else value
            if source in ("TA_ROC","TA_ROCP"):
                ratio += 1
            if not isfinite(ratio) or not isclose(unique.setdefault("TA_ROCR",ratio),ratio,
                                                rel_tol=1e-12,abs_tol=1e-14):
                raise ValueError("同窗价格比与涨幅冲突")
            continue
        if unique.setdefault(key, value) != value:
            raise ValueError("同义公式结果冲突")
    return len(unique)


def _day(s):
    if date.fromisoformat(s).isoformat() != s:
        raise ValueError("日期格式错误")
    return s


def _paired_path(pairs):
    """Net percentage returns, rebalanced only between strictly disjoint windows."""
    result = {}
    for k, label in enumerate(("candidate", "baseline")):
        nav = peak = 1.
        drawdown = 0.
        for item in pairs:
            value = item[k]
            if value < -100 or not isfinite(value):
                raise ValueError("净收益不符合无杠杆百分比口径")
            nav *= 1 + value/100
            if not isfinite(nav):
                raise ValueError("累计净值异常")
            peak = max(peak, nav)
            drawdown = max(drawdown, 100*(1-nav/peak))
        result[label] = dict(compounded_pct=100*(nav-1), max_drawdown_pct=drawdown)
    # A fixed chronological split is descriptive, never a tuned promotion threshold.
    middle = len(pairs)//2
    if middle:
        first, recent = (fmean(x-y for x, y in block) for block in (pairs[:middle], pairs[middle:]))
        result.update(early_gain_pp=first, recent_gain_pp=recent, turned_negative=recent < 0 <= first)
    return result


def _evaluate(plan, rows, attempts):
    calendar = plan["calendar"]
    pos = {d: i for i, d in enumerate(calendar)}
    bounds = [calendar[0], plan["validation"], plan["holdout"]]
    intervals = defaultdict(list)
    seen = set()
    purged = 0
    expected = plan.get("daily_members")
    for r in rows:
        a, b = r["day"], r["end"]
        if pos[b]-pos[a] != plan["bars"] or (a, r["code"]) in seen:
            raise ValueError("期限错误或重复证券")
        if not isinstance(r["code"],str) or not r["code"].strip():
            raise ValueError("证券身份缺失")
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
        if plan.get("return_unit") == "percent":
            if any(r.get(k) != plan[k] for k in ("universe", "cost_model", "version", "return_unit")):
                raise ValueError("名册、成本或版本与注册不一致")
            if min(x-cost, y-ref) < -100:
                raise ValueError("净收益低于无杠杆下界")
        intervals[phase, a, b].append((x-cost, y-ref))
    if {a for a, _ in seen} != set(calendar[:-plan["bars"]]):
        raise ValueError("缺少交易日，禁止选择性提交")
    if expected is not None:
        if (not isinstance(expected,dict) or set(expected)!=set(calendar[:-plan["bars"]])
                or any(not isinstance(codes,list) or len(codes)!=len(set(codes)) for codes in expected.values())
                or seen!={(d,c) for d,codes in expected.items() for c in codes}):
            raise ValueError("逐日对照名册不完整，不能遗漏失败样本")
    result = dict(research_only=True, purged=purged, attempts=attempts,
                  roster_verified=expected is not None)
    for phase, name in enumerate(("train", "validation", "holdout")):
        last, gains, dates, pairs = "", [], 0, []
        for (part, a, b), values in sorted(intervals.items()):
            if part != phase:
                continue
            dates += 1
            if a > last:
                pairs.append(tuple(fmean(column) for column in zip(*values)))
                gains.append(fmean(x-y for x, y in values))
                last = b
        if not gains:
            raise ValueError("缺完整分段")
        result[name] = dict(dates=dates, disjoint=len(gains), net_gain=fmean(gains),
                            volatility=stdev(gains) if len(gains)>1 else None,
                            positive=sum(g > 0 for g in gains))
        if plan.get("return_unit") == "percent":
            result[name]["path"] = _paired_path(pairs)
            result[name]["negative"] = sum(g<0 for g in gains)
            result[name]["flat"] = sum(g==0 for g in gains)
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
                if "return_unit" in plan and plan["return_unit"] != "percent":
                    raise ValueError("净值回撤仅支持百分比收益")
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
