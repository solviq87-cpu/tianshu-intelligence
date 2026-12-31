"""Opening match and end-of-day resonance research on verified evidence only.

V6_BO @ 9afcee50a5de318aa48b6bfa10e152120ec534f1
server.js 6286–92, 6417–66, 6521–31, 6569–6656, 15004–15215,
16049–70, 19945–46, 20351–63. src/core/auction-{source-rows,resonance-basis}.js
Only a completed opening match is supported. No indication-only preview,
new history, role prediction, probabilities, order or notification.
"""

from datetime import date, timedelta
from fractions import Fraction
from math import floor
import re

from contracts.daily_eligibility import warning_name
from contracts.observation import parse_timestamp
from tools.verify_daily import CHINA
from .facts import _check, _previous, _text
from .daily_patterns import _bars, _count, _number, _positive
from .pool_receipt import (closing_float_cap, identities, market_receipt, missing, projection,
                           reviewed_members, sequence, sector_roles as _roles)
from .wash import _profile, _rounded, _volumes


AUCTION_FIELDS = ("captured_at", "opening", "prior_seals", "source_order", "sectors")
_NAME = "竞价共振"
_BOARD = re.compile(r"(?:SH:stock:60|SZ:stock:(?:0[0123]|30))[0-9]{4}")
_JUNK = re.compile(r"^S|^\*ST|退", re.I)
_ORIGINS = {"initial": "原始空记录", "quant": "量化", "auction": "竞价", "intraday": "盘中动量"}


class _Missing(Exception):
    pass


def _need(value, why):
    if value is None:
        raise _Missing(why)
    return value


def _fields(item, keys):
    _check(isinstance(item, dict) and item.keys() == set(keys.split()), "竞价证据字段不符")


def _points(value):
    return min(100, max(0, floor(value + .5)))


def smooth_score(raw, entity_id, at, prior):
    """Read the previous actual write, shared across the three scan families.

    The archive owner must establish latest-write provenance. An initial
    record requires evidence of an empty history, not just an absent value.
    Returned ema is for audit only. Reading does not create another write.
    """
    if prior is None or raw is None:
        return None
    _fields(prior, "entity_id at known_at origin ema evidence_ref")
    when, last, known = map(parse_timestamp, (at, prior["at"], prior["known_at"]))
    _check(entity_id == prior["entity_id"] and isinstance(prior["origin"], str) and prior["origin"] in _ORIGINS
           and _text(prior["evidence_ref"]) and last <= known < when
           and all(v.microsecond % 1000 == 0 for v in (last, known, when)), "共享平滑历史身份、来源或时点冲突")
    old = _number(prior["ema"])
    _check((old is None) == (prior["origin"] == "initial"), "缺少上次实际平滑值或空历史依据")
    _check(old is None or 0 <= old <= 100 and (old * 10).denominator == 1, "原平滑值超出范围或精度")
    value = float(_number(raw))
    if old is not None and when - last <= timedelta(minutes=30):
        value = _rounded(.55 * value + .45 * float(old), 1)
    return dict(score=_points(value), ema=str(value))


def _reversal(points, prior, day, capture, matched):
    if points is None or isinstance(points, list) and len(points) < 4:
        raise _Missing("缺原竞价前四十只的完整指示价轨迹")
    _check(isinstance(points, list), "竞价轨迹格式错误")
    start, boundary, end = [parse_timestamp(day + "T09:" + m + ":00+08:00") for m in ("15", "20", "25")]
    earlier, peak, last = None, None, None
    for point in points:
        _fields(point, "at known_at high price")
        at, known = map(parse_timestamp, (point["at"], point["known_at"]))
        high, price = map(_positive, (point["high"], point["price"]))
        _check(start <= at <= end and at <= known <= capture and (not earlier or at > earlier)
               and high and price and high >= price, "竞价指示价与原时序不符")
        if at == end:
            _check(price == matched, "九点二十五分轨迹与实际撮合价冲突")
        if at < boundary:
            peak = max(peak or high, high)
        else:
            last = price
        earlier = at
    if not peak or not last:
        raise _Missing("竞价九点二十前后证据不全")
    return peak >= prior * 105 / 100 and last <= peak * 985 / 1000


def _strength(gain, quantile, main, net, reversal, role, cap):
    points = (10 if 2 <= gain <= 5.5 else 8 if 5.5 < gain <= 7 else 5 if 7 < gain <= 9
              else 2 if gain > 9 else 4)
    points += next((v for q, v in ((.01, 25), (.05, 20), (.15, 14), (.35, 8)) if quantile < q), 2)
    if gain > 7 and quantile > .05:
        points -= 14
    points += min(_rounded(main * 1.8, 1), 15) if main > 0 else -8 if net < 0 else -6
    if reversal:
        points -= 22
    if role:
        title, height, count = role
        _need(title, "前日封板关键量额并列，竞价强势角色待核")
        points += min(12, 3 * count) + {"龙头": 14, "龙二": 10, "中军": 8, "跟风": 0}[title]
        points += min(16, (height - 1) * 6) - (8 if count < 2 else 0)
    premium = next((v for c, v in ((5e11, -16), (2e11, -14), (1e11, -13), (3e10, -12)) if cap >= c),
                   12 if cap < 5e9 else 6)
    return _points(points + premium)


def _ordered(group, expected):
    items = _need(sequence(group), "缺完整原排名顺序或公示数量")
    _check(all(isinstance(item, dict) for item in items), "原排名条目错误")
    ids = identities([item.get("entity_id") for item in items])
    _check(ids <= expected, "原排名与本批名册冲突")
    if ids != expected:
        raise _Missing("原排名未覆盖本批全部适用证券")
    return items


def _strong(day, opening, live, capture, roles, *, closing=None):
    """Only verified matches enter the common opening calculation.

    A later close provides independent checks, never replacement inputs.
    """
    start = parse_timestamp(day + "T09:25:00+08:00")
    _check(start <= capture < start + timedelta(minutes=5), "竞价实报须在撮合后、连续竞价前取得")
    valid, amounts = [], {}
    for item in opening:
        _fields(item, "entity_id observation_id listed_date amount_cny volume_shares main_net_cny main_pct float_cap_cny minutes")
        key = item["entity_id"]
        reading = live[key]
        proof = _need((reading.get("auction") or {}).get("matched"), "缺实际开盘撮合，指示价不能替代")
        price = _need(_positive(proof.get("price")), "缺实际开盘撮合价")
        prior = _need(_positive(reading.get("prior")), "缺适用参考前收")
        ref = _need(proof.get("observation_id"), "缺实际撮合的原始观测标识")
        observed = _need(proof.get("source_time"), "缺实际撮合源时刻")
        received = _need(proof.get("received_time"), "缺实际撮合实收时刻")
        _check(reading["entity_id"] == key and item["observation_id"] == ref and _text(ref)
               and start <= parse_timestamp(observed) <= parse_timestamp(received) <= capture,
               "竞价原始撮合、时点或证券身份冲突")
        amount = _need(_positive(item["amount_cny"]), "缺实报撮合额")
        volume = _need(_count(item["volume_shares"]), "缺实报撮合股数")
        _check(volume and amount == price * volume, "竞价成交价量额不符")
        if closing is not None:
            row = closing[key]
            stock = row.get("bar") or {}
            _check(reading["name"] == row["name"] and reading["sector"] == row["sector"]
                   and prior == _positive(row["prior"]), "竞价原始撮合、时点或证券身份冲突")
            if not stock.get("open") or row.get("amount") is None or stock.get("volume") is None:
                raise _Missing("缺同日不复权开盘价或成交量额")
            _check(price == _positive(stock["open"]) and amount <= _positive(row["amount"])
                   and volume <= _positive(stock["volume"]), "竞价成交价量额与同批行情不符")
        amounts[key] = amount
        listed = _need(item["listed_date"], "缺上市日原件")
        _check(isinstance(listed, str) and date.fromisoformat(listed).isoformat() == listed and listed <= day,
               "上市日期与交易日冲突")
        if (warning_name(key, reading["name"]) or _JUNK.search(reading["name"])
                or (date.fromisoformat(day) - date.fromisoformat(listed)).days < 60):
            continue
        gain = _rounded((float(price) - float(prior)) / float(prior) * 100, 2)
        valid.append((key, gain, item))
    ranks = {key: i / len(amounts) for i, key in enumerate(sorted(amounts, key=amounts.get, reverse=True))}
    shortlist = [r for r in valid if r[1] >= 1.5]
    if len(shortlist) < 20:
        shortlist = [r for r in valid if r[1] > .5]
    scored = []
    for i, (key, gain, item) in enumerate(shortlist):
        main, net = _number(item["main_pct"]), _number(item["main_net_cny"])
        cap = _positive(item["float_cap_cny"])
        if None in (main, net, cap):
            raise _Missing("缺竞价主力资金、占比或流通市值原件")
        _check(abs(main) <= 100 and abs(net) <= amounts[key] and main * net >= 0
               and abs(main - 100 * net / amounts[key]) <= Fraction(1, 200), "竞价资金与实际撮合额冲突")
        reversal = i < 40 and _reversal(item["minutes"], _positive(live[key]["prior"]), day, capture,
                                         _positive(live[key]["auction"]["matched"]["price"]))
        score = _strength(gain, ranks[key], float(main), net, reversal, roles.get(key), cap)
        scored.append((key, score, gain, cap, reversal))
    scored.sort(key=lambda r: r[1], reverse=True)
    return {k: (s, g, reversal) for k, s, g, cap, reversal in scored[:60]
            if cap >= 3_500_000_000 or g > 9 or s >= 85}


def _prior_roles(p, rows, previous_bars, capture, rotation):
    prior = _need(p["prior_seals"], "缺撮合时可见的原封板名册")
    _fields(prior, "trade_date known_at seals")
    previous = prior["trade_date"]
    _check(rotation.get("previous_trade_date") in (None, previous) and previous < p["trade_date"]
           and parse_timestamp(previous + "T15:00:00+08:00")
           <= parse_timestamp(prior["known_at"]) <= capture, "前日封板原件在撮合时不可知")
    before = []
    for item in _need(sequence(prior["seals"]), "原封板名册不完整"):
        _fields(item, "entity_id sector streak amount_cny")
        height = _need(_count(item["streak"]), "缺前日连板高度")
        amount = _need(_positive(item["amount_cny"]), "缺前日封板金额")
        before.append((item["entity_id"], item["sector"], height, amount))
    prior_ids = identities([v[0] for v in before])
    if not prior_ids <= rows.keys():
        raise _Missing("前日封板缺同股历史对照")
    for key in rows:
        ref = previous_bars.get(key)
        if not ref or ref["trade_date"] != previous:
            raise _Missing("相邻交易日与原封板归属缺证")
        _check(ref.get("entity_id", key) == key and (not ref.get("as_of") or parse_timestamp(ref["as_of"]) <= capture)
               and ref.get("price_basis", "unadjusted") == "unadjusted",
               "前日封板引用他股、价基不符或竞价后才可知的历史")
        _check(_need(_positive(ref.get("close")), "缺上一交易日收盘价") == _positive(rows[key]["prior"]),
               "竞价前收与上一交易日不符")
        if ref.get("upper_limit"):
            _check((_positive(ref["close"]) == _positive(ref["upper_limit"])) == (key in prior_ids),
                   "上一交易日封板名册冲突")
    prior_roles = _roles(before)
    for key, height in rotation.get("previous_streaks", {}).items():
        _check((prior_roles[key][1] if key in prior_roles else 0) == height, "上一交易日连板高度冲突")
    for key, _, _, amount in before:
        _check(amount == _need(_positive(previous_bars[key].get("amount")), "缺上一交易日封板金额"),
               "上一交易日封板金额冲突")
    return prior_roles


def opening_ranking(data, live, histories):
    """Return the opening strength list at capture, before any closing evidence.

    The caller checks the original market scope and the publication time.
    Previous unadjusted sessions must end strictly before today's opening.
    """

    day, capture = data["trade_date"], parse_timestamp(data["captured_at"])
    boards = {k for k in live if _BOARD.fullmatch(k)}
    if not boards or not histories:
        raise _Missing("缺主板、创业板撮合或前日历史")
    opening = _ordered(data["opening"], boards)
    last_day = _previous(day)
    previous = {}
    for key in live:
        history = histories.get(key)
        if not history:
            raise _Missing("缺相邻交易日原件")
        bar = history[-1]
        _check(bar["trade_date"] < day, "开盘核验不可使用当天或未来日线")
        if bar["trade_date"] != last_day:
            raise _Missing("历史未覆盖前一交易日")
        previous[key] = bar
    roles = _prior_roles(data, live, previous, capture, {})
    strong = _strong(day, opening, live, capture, roles)
    records = {r["entity_id"]: r for r in opening}
    result = []
    for key, (score, gain, reversal) in strong.items():
        item = records[key]
        why = [f"开盘撮合强势分 {score}，较前收 {gain:+.2f}%",
               f"实报撮合 {item['volume_shares']} 股，成交 {item['amount_cny']} 元，主力净占比 {item['main_pct']}%"]
        if key in roles:
            title, height, count = roles[key]
            why.append(f"前日板块封板 {count} 只，原角色为{title}，{height} 连板")
        if reversal:
            why.append("九点二十分后指示价从此前高位回落，触发原扣分项")
        result.append((key, why))
    return result


def _ladders(p, rows, live, histories, capture, rotation):
    previous = {}
    for key in rows:
        history = histories.get(key, ())
        if len(history) < 2 or history[-1]["trade_date"] != p["trade_date"]:
            raise _Missing("相邻交易日与原封板归属缺证")
        previous[key] = history[-2]
    prior_roles = _prior_roles(p, rows, previous, capture, rotation)
    after = []
    for key in p["current_seals"]["items"]:
        tape = _need(live.get(key), "缺当日封板原件")
        relay = tape.get("relay") or {}
        if tape.get("kind") != "close" or relay.get("confirmed_close") is not True or not tape.get("price"):
            raise _Missing("缺当日确认封板，不能推定板块角色")
        row = rows[key]
        _check(tape["sector"] == row["sector"] and _positive(tape["price"]) == _positive(row["price"])
               and _positive(relay["amount_cny"]) == _positive(tape.get("_auction_cny", row["amount"]))
               and relay["streak"] == (prior_roles[key][1] + 1 if key in prior_roles else 1),
               "收盘封板与量价、相邻连板证据不符")
        after.append((key, row["sector"], relay["streak"], _positive(row["amount"])))
    return prior_roles, _roles(after)


def _flows(group, rows, day, source):
    """Rebuild the original stable sector order from same-day funds."""
    sectors, net = {}, {}
    for item in _need(sequence(group), "缺完整板块资金原件"):
        _fields(item, "name flows")
        name = item["name"]
        _check(_text(name) and name not in sectors and name != "未知", "板块缺失或重复")
        proof = item["flows"]
        if not isinstance(proof, list) or not proof:
            raise _Missing("缺板块当日资金原件")
        latest = proof[-1]
        _fields(latest, "trade_date known_at main_net_cny")
        _check(latest["trade_date"] == day and parse_timestamp(day + "T15:00:00+08:00")
               <= parse_timestamp(latest["known_at"]) <= source, "板块资金跨日或晚于本次扫描")
        net[name] = _need(_number(latest["main_net_cny"]), "缺板块当日资金")
        sectors[name] = proof
    if {r["sector"] for r in rows.values()} != sectors.keys():
        raise _Missing("未覆盖同批原板块资金")
    order = sorted(net, key=net.get, reverse=True)
    return {name: (i, sectors[name]) for i, name in enumerate(order, 1)}


def _composite(auction, rank, flows, change, role):
    score = min(45, .9 * auction[0]) if auction else 0
    score += 18 if rank <= 3 else 12 if rank <= 5 else 6 if rank <= 10 else 2
    high, drawdown = flows[-3], 0
    for value in flows[-2:]:
        high = max(high, value)
        if high:
            drawdown = max(drawdown, (high - value) / abs(high))
    score += min(15, max(0, sum(flows) / 1e9 * .5))
    score -= min(10, drawdown * 10)
    score += min(12, max(0, (auction[1] if auction else change) * 2))
    if role:
        title = _need(role[0], "当日封板关键量额并列，竞价共振角色待核")
        score += {"龙头": 8, "龙二": 5, "中军": 3, "跟风": 1}[title]
    return _points(score)


def _resonance(run, p, rows, boards, strong, roles, histories, stamp):
    source = parse_timestamp(stamp)
    sectors = _flows(p["sectors"], rows, run["trade_date"], source)
    ranked = []
    for quote in _ordered(p["source_order"], rows.keys()):
        _fields(quote, "entity_id prior")
        key = quote["entity_id"]
        row = rows[key]
        if key not in boards or warning_name(key, row["name"]) or _JUNK.search(row["name"]):
            continue
        cap = closing_float_cap(run, row, source)
        if _need(cap, "缺收盘流通市值") < 4_000_000_000:
            continue
        rank, proof = sectors[row["sector"]]
        auction = strong.get(key)
        change = float(_number(row["pct"]))
        if not auction and (rank > 20 or abs(change) < 2):
            continue
        if not isinstance(proof, list) or len(proof) != 5 or len(histories[key]) < 5:
            raise _Missing("缺连续五日板块资金原件")
        flows = []
        for item, bar in zip(proof, histories[key][-5:]):
            _fields(item, "trade_date known_at main_net_cny")
            _check(item["trade_date"] == bar["trade_date"] and parse_timestamp(item["trade_date"] + "T15:00:00+08:00")
                   <= parse_timestamp(item["known_at"]) <= source, "板块资金跨日或晚于本次扫描")
            flows.append(float(_need(_number(item["main_net_cny"]), "板块资金缺证")))
        points = _composite(auction, rank, flows, change, roles.get(key))
        smoothed = _need(smooth_score(points, key, stamp, quote["prior"]), "缺原共享平滑写入或空历史证明")
        why = [f"开盘撮合强势分 {auction[0]}" if auction else "仅强板块与涨跌幅入围，未命中竞价强势榜",
               f"板块第 {rank}，综合分 {points}，平滑后 {smoothed['score']}（前次来源为{_ORIGINS[quote['prior']['origin']]}）"]
        ranked.append((smoothed["score"], row, why))
    ranked.sort(key=lambda v: v[0], reverse=True)
    return ranked[:20]


def _adjust(run, top, histories):
    adjusted = []
    cutoff = parse_timestamp(run["as_of"])
    for value, row, why in top:
        bars = _bars(histories[row["entity_id"]][-60:], row, run["trade_date"], cutoff)
        if (len(bars) < 60 or any(not b["volume"] or b["volume"] < 0 or b["pct"] is None
                                  or abs(b["pct"]) > 100 for b in bars)):
            raise _Missing("缺六十根同口径日线、量能或前收")
        _check(all(a["close"] == b["prior"] for a, b in zip(bars, bars[1:])), "历史价基不连续")
        closes = [float(b["close"]) for b in bars]
        volumes = [float(b["volume"]) for b in bars]
        verdict = _volumes(volumes, [float(b["pct"]) for b in bars])[-1]
        if min(closes) == max(closes) or verdict == "unknown":
            raise _Missing("成交分布或量能不可判")
        chip = 2 * _profile(closes, volumes)
        volume = {"bad": -4, "warn": -2, "healthy": 0}[verdict]
        final = max(0, min(100, max(0, value + chip)) + volume)
        adjusted.append((final, row, why + [f"截至核算时的成交分布估算 {chip:+d}，量能 {volume:+d}，调整后 {final} 分"]))
    adjusted.sort(key=lambda v: v[0], reverse=True)
    return [(row, why) for _, row, why in adjusted]


def auction_projection(run, packet, *, member, session=None, histories=None):
    """Caller supplies authorised source order, sector flows, prior EMA records
    and histories verified for calendar continuity, unadjusted basis and scope.
    """
    if packet is None:
        return {}, {}
    try:
        p, rows, _ = _need(market_receipt(run, packet, AUCTION_FIELDS, require_breadth=True),
                           "全量竞价原件不完整")
        if not session or not histories:
            raise _Missing("缺同批成交、连续历史或市场全量覆盖对账")
        stamp = packet["source_time"]
        source = parse_timestamp(stamp)
        capture = parse_timestamp(p["captured_at"])
        day = run["trade_date"]
        _check(all(run[k] == session[k] for k in ("mode", "trade_date", "batch_id"))
               and source.astimezone(CHINA).date().isoformat() == day
               and capture <= parse_timestamp(session["as_of"]) <= source
               and all(parse_timestamp(day + "T15:00:00+08:00") <= parse_timestamp(row["source_time"]) <= source
                       and ("verified_at" in run or parse_timestamp(row["received_time"]) <= source)
                       for row in rows.values()),
               "原竞价与收盘扫描批次或时点冲突")
        boards = {k for k in rows if _BOARD.fullmatch(k)}
        live = {r["entity_id"]: r for r in session["rows"]}
        _check(len(live) == len(session["rows"]), "竞价时序重复证券")
        if not boards or not boards <= live.keys():
            raise _Missing("未齐备主板、创业板撮合原件")
        opening = _ordered(p["opening"], boards)
        histories = {key: [bar for bar in histories.get(key, ()) if bar["trade_date"] <= day][-60:] for key in rows}
        prior, roles = _ladders(p, rows, live, histories, capture, run.get("rotation_evidence") or {})
        strong = _strong(day, opening, live, capture, prior, closing=rows)
        top = _resonance(run, p, rows, boards, strong, roles, histories, stamp)
        results = reviewed_members(_adjust(run, top, histories), session.get("frozen_opening"), live)
        return projection(_NAME, results, member,
                          "收盘研究。竞价强势榜或强板块量价入围，先按共享平滑分取二十，再按成交分布和量能调整")
    except _Missing as gap:
        return missing(_NAME, run, str(gap))
