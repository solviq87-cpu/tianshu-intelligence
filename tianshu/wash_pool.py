"""Close-only, all-board wash observation. No write path or trading authority.

Predicate references at 9afcee50a5de318aa48b6bfa10e152120ec534f1, V6_BO:
server.js 7654–77, 7711–17, 16770–16962, 28378–89,
src/core/quote-observation-view.js 154–216,
src/server/repair-pattern-runtime.js 17–65, 83–123, 184–235,
src/strategy/repair-pattern-research.js 315–438, 456–58, 538–83,
src/strategy/volume-process-research.js 283–95.
"""

from datetime import date, timedelta
from fractions import Fraction
import re

from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA, _quote_number
from .facts import _check, _fingerprint, _previous, _text
from .daily_patterns import _bars, _number, _positive
from .pool_receipt import identities, market_receipt, missing, projection, sequence
from .wash import _avg, _rounded, wash_evidence


WASH_POOL_FIELDS = ("source_order", "sector_funds", "continuity")
_NAME = "洗盘观察"
_PRIORITY = ("repair_confirmed", "repair_candidate", "observing", "weakening", "insufficient_evidence")
_JUNK = re.compile(r"^(S|\*ST)|退", re.I)
_METHODS = ("vendor-order-size-estimate", "vendor-active-order-estimate")


def _close(day):
    return parse_timestamp(day + "T15:00:00+08:00")


def _resume(run, p, previous):
    # Only the caller can prove absence of any prior journal (False), or
    # supply the previous journal after checking it against its original run.
    link = p["continuity"]
    if previous is None or link is None:
        return None
    _check(isinstance(link, dict) and link.keys() == {"kind", "known_at", "evidence_ref", "previous_digest"}
           and _text(link["evidence_ref"]) and link["kind"] in ("origin", "continue")
           and _close(run["trade_date"]) <= parse_timestamp(link["known_at"]) <= parse_timestamp(p["known_at"]),
           "洗盘跟踪起点或续接凭据无效")
    if link["kind"] == "origin":
        _check(previous is False and link["previous_digest"] is None, "不可重置既有洗盘跟踪档")
        return {}
    if previous is False:
        return None
    _check(isinstance(previous, dict) and previous.get("mode") == run["mode"]
           and previous.get("digest") == link["previous_digest"]
           and _fingerprint({k: v for k, v in previous.items() if k != "digest"}) == previous.get("digest")
           and isinstance(previous.get("records"), dict), "洗盘跟踪前档摘要或用途不符")
    yesterday = _previous(run["trade_date"])
    if previous["trade_date"] != yesterday:
        return None
    _check((run.get("rotation_evidence") or {}).get("previous_trade_date") in (None, yesterday),
           "洗盘跟踪前档与交易日历冲突")
    prior = parse_timestamp(previous["as_of"])
    _check(_close(yesterday) <= prior < _close(run["trade_date"]), "洗盘跟踪档原判时间冲突")
    today, cutoff = date.fromisoformat(run["trade_date"]), parse_timestamp(run["as_of"])
    records = {}
    for key, record in previous["records"].items():
        changed = parse_timestamp(record["changed_at"])
        _check(changed <= prior and record["state"] in _PRIORITY
               and record["lifecycle"] in ("active", "expired", "invalidated"), "洗盘跟踪前档状态不符")
        if changed.astimezone(CHINA).date() < today - timedelta(days=7):
            continue
        if record["lifecycle"] == "active" and record["valid_until"] is not None:
            expiry = parse_timestamp(record["valid_until"])
            _check(expiry == _close(record["data_date"]) + timedelta(hours=72), "洗盘跟踪期限不符")
            if cutoff >= expiry:
                record = record | dict(lifecycle="expired", changed_at=run["as_of"])
        records[key] = {**record, "levels": dict(record["levels"])}
    return records


def _ranks(p, rows, sealed, cutoff):
    funds = sequence(p["sector_funds"])
    if not funds:
        return None
    names, codes, matched = {}, set(), set()
    last = None
    known = parse_timestamp(p["known_at"])
    for rank, item in enumerate(funds, 1):
        _check(isinstance(item, dict) and item.keys() == {"sector", "code", "net_cny", "method",
               "source_time", "received_time", "seals"} and isinstance(item["seals"], list),
               "洗盘缺原始板块资金、估算方法或涨停名册")
        name, code = item["sector"], item["code"]
        _check(_text(name) and _text(code) and name != "未知" and name not in names and code not in codes,
               "洗盘板块名称或代码冲突")
        codes.add(code)
        members = identities(item["seals"])
        _check(members <= sealed and all(rows[k]["sector"] == name for k in members), "洗盘板块封板名册冲突")
        matched.update(members)
        when, receipt = parse_timestamp(item["source_time"]), parse_timestamp(item["received_time"])
        _check(when <= receipt <= known, "洗盘资金原始时点、接收或可知时点冲突")
        if (item["method"] not in _METHODS or cutoff - when > timedelta(seconds=15)
                or when.astimezone(CHINA).date().isoformat() != p["trade_date"]):
            return None
        net = float(_quote_number(item["net_cny"]))
        _check(last is None or net <= last, "洗盘资金原序与净流入排名冲突")
        # Avoid imposing Python collation on a tie at either cutoff.
        if rank in (26, 51) and last == net:
            return None
        names[name] = (bool(members) or rank <= 25, bool(members) or rank <= 50)
        last = net
    return names if matched == sealed else None


def _screen(rows, group, ranks, samples):
    order = sequence(group)
    if order is None or len(order) != len(rows):
        return None
    _check(all(isinstance(s, dict) and s.keys() == {"entity_id", "sector", "pct"} for s in order)
           and identities([s["entity_id"] for s in order]) == rows.keys()
           and len({k[-6:] for k in rows}) == len(rows), "洗盘原序与证券名册冲突")
    changes = {}
    total = 0.
    for item in order:
        key = item["entity_id"]
        r = rows[key]
        pct = Fraction(_quote_number(item["pct"]))
        exact = 100 * (_positive(r["price"])/_positive(r["prior"]) - 1)
        _check(item["sector"] == r["sector"] and pct*exact >= 0 and (pct*100).denominator == 1
               and abs(pct-exact) <= Fraction(1, 200), "洗盘原行情板块或涨幅冲突")
        if not _JUNK.search(r["name"]):
            changes[key] = float(pct)
            total += float(pct)
    if not changes:
        return None
    mean = _rounded(total / len(changes), 2)
    correction, accumulation = [], []
    for key, pct in changes.items():
        r = rows[key]
        if not key[-6:].startswith(("00", "60", "30")) or not -6 <= pct <= 2:
            continue
        sector = r["sector"]
        if re.search("证券|券商|期货|多元金融", sector):
            continue
        if sector not in ranks:
            return None
        if mean > -2 and not ranks[sector][1]:
            continue
        amount, turn = _number(r.get("amount")), _number(r.get("turnover"))
        if amount is None or turn is None or key not in samples:
            return None
        cap = _positive(samples[key][1].get("float_cap_cny"))
        if cap is None:
            return None
        if 0 < _rounded(float(cap)/1e8, 1) < 40:
            continue
        if -5.5 <= pct <= -.5 and amount >= 100_000_000 and 1.5 <= turn <= 18:
            correction.append(key)
        if amount >= 150_000_000 and 1 <= turn <= 15:
            accumulation.append(key)
    def priority(key):
        return -float(rows[key]["amount"])
    first = sorted(correction, key=priority)[:48]
    second = sorted((k for k in accumulation if k not in first), key=priority)[:30]
    return mean, first + second


def _queue(rows, records, initial):
    def priority(key):
        old = records[key]
        day = date.fromisoformat(old["data_date"]).toordinal() if old["data_date"] else 0
        return old["lifecycle"] != "active", _PRIORITY.index(old["state"]), -day, key[-6:]
    tracked = sorted(records.keys() & rows.keys(), key=priority)
    urgent = [k for k in tracked if records[k]["lifecycle"] == "active" and records[k]["state"] in _PRIORITY[:2]]
    return list(dict.fromkeys(urgent + initial + tracked))[:128]


def _price_setups(close, high, low, vol, ma20, rising, top, floor, h10, l10, threshold, trend):
    price = close[-1]
    spread = [(h-l)/c for h, l, c in zip(high, low, close)]
    earlier = _avg(spread[-16:-6])
    tight = earlier > 0 and _avg(spread[-6:-1]) <= .75*earlier
    dry = _avg(vol[-6:-1]) <= .85*_avg(vol[-21:-6])
    holds = min(low[-3:]) >= .995*min(low[-8:-3])
    reclaim = price >= _avg(close[-5:]) and price > close[-2]
    distance = next(i for i in range(1, 21) if high[-i-1] == top)
    tests = (
        (top/floor-1 <= .12 and rising and tight and dry, top*1.003),
        (trend >= 6 and -15 <= 100*(min(close[-6:-1])/top-1) <= -3 and 3 <= distance <= 15
         and price >= .97*ma20 and rising and holds, threshold),
        (8 <= 100*(close[-12]/close[-31]-1) <= 35 and h10/l10-1 <= .12 and l10 >= .88*close[-12]
         and _avg(vol[-11:-1]) <= .85*_avg(vol[-31:-11]), h10*1.003),
        (min(low[-6:-1]) >= min(low[-11:-6])*1.005 and min(low[-11:-6]) >= min(low[-16:-11])*1.005
         and rising and price > ma20, h10*1.003),
    )
    return tests, holds, tight, dry, reclaim


def _price_levels(close, high, low):
    ma20 = _avg(close[-20:])
    rising = ma20 >= _avg(close[-25:-5])
    top, floor = max(high[-21:-1]), min(low[-21:-1])
    h10, l10 = max(high[-11:-1]), min(low[-11:-1])
    threshold = max(_avg(close[-10:]), max(high[-4:-1])) * 1.003
    trend = 100*(close[-11]/close[-31]-1)
    return ma20, rising, top, floor, h10, l10, threshold, trend


def research_setups(bars):
    """Only the four setup predicates. No lifecycle, confirmation or admission."""
    if len(bars) < 40 or any(not b["volume"] for b in bars[-40:]):
        return []
    close, high, low, vol = ([float(b[k]) for b in bars[-40:]] for k in ("close", "high", "low", "volume"))
    levels = _price_levels(close, high, low)
    tests, *_ = _price_setups(close, high, low, vol, *levels)
    labels = ("平台收窄缩量", "趋势回踩企稳", "上行后缩量整理", "低点逐段抬升")
    return [dict(name=name, hit=passed, reasons=[
        f"末收 {close[-1]:.2f}，二十日均线 {levels[0]:.3f}，形态确认参考 {line:.3f}",
        "仅核形态前置条件，未核资金、限价、权益变动与失效状态"])
        for name, (passed, line) in zip(labels, tests)]


def _repair(bars, limits, prior):
    """Compute only membership-relevant state and levels for the next close."""
    close, high, low, vol = ([float(b[k]) for b in bars] for k in ("close", "high", "low", "volume"))
    amount = [float(b["amount"]) for b in bars[-20:]]
    enough = _avg(sorted(amount)[9:11]) >= 20_000_000 and amount[-1] >= 10_000_000
    price = close[-1]
    ma20, rising, top, floor, h10, l10, threshold, trend = _price_levels(close, high, low)
    support = max(l10, min(ma20, min(low[-5:])))
    frozen = prior and prior["lifecycle"] == "active" and prior["levels"]
    failed = frozen and (price < float(frozen["invalidation"]) or
                         prior["state"] == "repair_confirmed" and price < .99*float(frozen["confirmation"]))
    extended = price/ma20 > 1.2 or trend > 40 or 100*(price/close[-21]-1) > 40
    extreme = limits >= 2 or extended
    ratio = vol[-1]/_avg(vol[-21:-1])
    broken = (failed or price < .99*floor or price < ma20*.97 and not rising or 100*(price/top-1) < -15
              or 100*(price/close[-2]-1) <= -3 and ratio >= 1.5 and (extended or trend >= 8 or price < ma20))
    for i in range(len(close)-11, len(close)-1):
        peak = max(high[i-20:i])
        if close[i] > peak*1.003 and vol[i] >= 1.25*_avg(vol[i-20:i]):
            broken = broken or price < .99*peak
            break
    tests, holds, tight, dry, reclaim = _price_setups(
        close, high, low, vol, ma20, rising, top, floor, h10, l10, threshold, trend)
    ready = [level for passed, level in tests if passed]
    strong = high[-1] > low[-1] and (price-low[-1])/(high[-1]-low[-1]) >= .65
    confirmed = (ready and price > min(ready) and ratio >= 1.25 and strong and price > close[-2]
                 and not extreme and not broken)
    if not enough:
        state = "insufficient_evidence"
    elif broken:
        state = "weakening"
    elif confirmed:
        state = "repair_confirmed"
    elif not extreme and ready and holds and (tight or dry or reclaim):
        state = "repair_candidate"
    else:
        state = "observing"
    withdrawn = prior and prior["state"] in _PRIORITY[:2] and state in ("observing", "insufficient_evidence")
    levels = dict(frozen) if frozen else {k: str(_rounded(v, 6)) for k, v in dict(support=support,
        confirmation=min(ready) if confirmed else threshold, invalidation=support*.99).items()}
    return dict(state=state, levels=levels, ordinary=not extreme,
                lifecycle="invalidated" if withdrawn or state == "weakening" else "active")


def _judge(run, row, sample, prior, ranks, mean, sealed):
    raw, features = sample
    proof = features.get("wash")
    if not proof or row["sector"] not in ranks or len(raw) < 40:
        return None
    day, at = run["trade_date"], parse_timestamp(run["as_of"])
    _check(proof["batch_id"] == run["batch_id"] and proof["trade_date"] == day
           and proof["entity_id"] == row["entity_id"] and proof["sector"] == row["sector"]
           and proof["sector_hot"] is ranks[row["sector"]][0] and float(proof["market_mean_pct"]) == mean
           and _close(day) <= parse_timestamp(proof["known_at"]) <= at,
           "洗盘全市场均幅、板块热度或逐股原件冲突")
    window = raw[-120:]
    bars = _bars(window, row, day, at)
    if (len(window) != len(bars) or any(not b["volume"] or not b["prior"] for b in bars)
            or any(b["amount"] is None for b in bars[-20:])
            or any(b.get("upper_limit") is None for b in window[-3:])):
        return None
    for b in window:
        instant = parse_timestamp(b["as_of"])
        _check(b["entity_id"] == row["entity_id"] and _close(b["trade_date"]) <= instant <= at
               and instant.astimezone(CHINA).date().isoformat() == b["trade_date"],
               "洗盘历史的证券、日期或已知时间冲突")
    if any(a["close"] != b["prior"] or _previous(b["trade_date"]) != a["trade_date"]
           for a, b in zip(bars, bars[1:])):
        return None
    if prior:
        old = next((b for b in window if b["trade_date"] == prior["data_date"]), None)
        _check(old is not None and _fingerprint(old) == prior["bar_digest"],
               "洗盘跨日跟踪的原始日线被替换")
    limits = 0
    for bar in window[-3:]:
        upper = _positive(bar["upper_limit"])
        _check(_positive(bar["high"]) <= upper, "洗盘历史日线与涨停价冲突")
        limits += _positive(bar["close"]) == upper
    _check((_positive(window[-1]["upper_limit"]) == bars[-1]["close"]) == (row["entity_id"] in sealed),
           "洗盘当日限价与封板名册不一致")
    repair = _repair(bars, limits, prior)
    repair.update(snapshot_id=row["snapshot_id"], data_date=day, changed_at=run["as_of"],
                  valid_until=(_close(day) + timedelta(hours=72)).isoformat(),
                  bar_digest=_fingerprint(window[-1]), evidence_digest=_fingerprint([window, proof]))
    if (not repair["ordinary"] or repair["lifecycle"] != "active" or repair["state"] == "insufficient_evidence"
            or _JUNK.search(row["name"]) or proof["negative_news"]):
        return repair, None
    if row["status"] == "blocked":
        # Single-stock evidence stops at the daily veto. Its original score
        # is unavailable, so a lower-ranked stock must never take its place.
        return None
    fact = features.get("wash_fact")
    if fact is None:
        fact = wash_evidence(row, window, features, trade_date=day, as_of=run["as_of"])
    if fact["hit"] is None:
        return None
    return repair, fact if fact["hit"] else None


def wash_pool_projection(run, packet, *, member, samples, previous):
    """Return (projection, annotations, private journal) for one atomic capture.

    The importer binds original source permissions and same-purpose receipts,
    supplies checked raw unadjusted bars with reported CNY amounts, and may
    pass wash_fact only as an in-memory result of wash_evidence on that input.
    No prior state or precomputed decisions are accepted from the market file.
    """
    def incomplete(reason):
        return (*missing(_NAME, run, reason), None)

    if packet is None:
        return {}, {}, None
    receipt = market_receipt(run, packet, WASH_POOL_FIELDS, require_breadth=True)
    if receipt is None:
        return incomplete("缺全市场原始名册、同日封板或有效覆盖分母")
    p, rows, sealed = receipt
    records = _resume(run, p, previous)
    if records is None:
        return incomplete("缺获准起点或连续前一交易日跟踪档")
    offline = r"simulat|fixture|mock|synthetic|(?:^|[-_:/.\s])(?:demo|paper|backtest|import(?:ed)?|test)(?:$|[-_:/.\s])"
    if any(re.search(offline, label, re.I) for label in (p["upstream"], packet["source"])):
        return incomplete("离线示例来源不可作为原时点板块资金")
    ranks = _ranks(p, rows, sealed, parse_timestamp(run["as_of"]))
    if not ranks:
        return incomplete("缺同日有效板块资金原序或完整封板归属，或排名在门槛处并列")
    screen = _screen(rows, p["source_order"], ranks, samples)
    if screen is None:
        return incomplete("缺市场原序、完整板块或预筛量额及市值")
    mean, initial = screen
    if any(r["lifecycle"] == "active" and r["state"] in _PRIORITY[:3]
           for k, r in records.items() if k not in rows):
        return incomplete("在跟踪证券缺当日原始行情，不能占用或释放深判位置")
    queue = _queue(rows, records, initial)
    hits = []
    for key in queue:
        judged = key in samples and _judge(run, rows[key], samples[key], records.get(key), ranks, mean, sealed)
        if not judged:
            return incomplete("深判名单缺连续日线、限价、新闻、资金或风险前名次证据")
        record, fact = judged
        records[key] = record
        if fact:
            hits.append((key, fact["score"], float(samples[key][1]["wash"]["main_net_cny"]), fact))
    hits.sort(key=lambda h: (-h[1], -h[2]))
    kept = []
    for i, (k, score, net, fact) in enumerate(hits[:12], 1):
        reasons = [f"原判{fact['shape']}，排序分 {score}", f"当日主力净流入 {net:,.2f} 元",
                   f"完整候选中第 {i} 位，普通趋势跟踪有效"]
        if fact.get("warning"):
            reasons.append(fact["warning"])
        kept.append((rows[k], reasons))
    journal = {k: run[k] for k in ("mode", "trade_date", "batch_id", "as_of")}
    journal.update(records=records, previous_digest=p["continuity"]["previous_digest"],
                   source_digest=_fingerprint(packet), scanned=queue)
    journal["digest"] = _fingerprint(journal)
    reason = (f"全市场成交 {len(rows)} 只，剔除原证券名称风险后均幅 {mean:+.2f}%，预筛 {len(initial)} 只，"
              f"含跨日跟踪共深判 {len(queue)} 只，符合 {len(hits)} 只，按分数及主力净流入取前十二")
    return (*projection(_NAME, kept, member, reason), journal)
