"""Sample-only observations. Never create a decision, ranked pool or dated sector roster."""
from collections import defaultdict
from hashlib import sha256
from itertools import groupby, takewhile

from . import daily_patterns as dp
from .collection_state import decode, private_read


def industries(rows, pages, sources):
    names = {r["entity"][-6:]+"."+r["entity"][:2]: r for r in rows}
    matches = defaultdict(set)
    for page in pages:
        try:
            path, digest = page
            raw = private_read(path)
            if sha256(raw).hexdigest() != digest:
                raise ValueError
            data = decode(raw)["result"]
            if data["ErrorId"] != "0" or not isinstance(data["Value"], dict):
                raise ValueError
        except (ValueError, TypeError, OSError, KeyError):
            sources.append(dict(source="通达信行业", received=None, sha256="未核",
                                error="行业原页缺失或校验失败"))
            continue
        sources.append(dict(source="通达信行业", received=None, sha256=digest))
        for code in names.keys() & data["Value"].keys():
            item = data["Value"][code]
            if not isinstance(item, dict):
                continue
            key, label = item.get("rs_hycode_sim"), item.get("rs_hyname")
            if (names[code].get("name") and names[code]["name"] == item.get("Name")
                    and all(isinstance(v, str) and v.strip() for v in (key, label))):
                matches[code].add((key, label))
    for code, row in names.items():
        if len(matches[code]) == 1:
            key, name = next(iter(matches[code]))
            row["industry"] = dict(code=key, name=name)


def components(items, extra=None):
    bars = []
    for item in reversed(items[-61:]):
        bar = {k: dp._positive(item[k+"_cny"]) for k in ("open", "high", "low")}
        bar["close"] = dp._positive(item["close_cny_unadjusted"])
        if None in bar.values():
            break
        bar.update(volume=dp._number(item["volume_shares"]), amount=dp._number(item["amount_cny"]),
                   pct=None, limit_pct=None)
        bars.append(bar)
    bars.reverse()
    if not bars:
        return {}
    price = bars[-1]["close"]
    row = dict(price=items[-1]["close_cny_unadjusted"], name="", prior=None)
    checks = dp._fourteen(row, bars, extra or {}, dp._averages(bars), dp._left_peak(bars), {}, (None, ""))
    result = {"十四条件": checks}
    if len(bars) >= 21:
        quant = dp._volume_breakout(bars, price)
        result["量化发现"] = result["全部命中"] = [dp._result(*quant)]
        m20 = dp._mean(bars[-20:], "close")
        rising = m20 >= dp._mean(bars[-21:-1], "close") * dp.F(499, 500)
        result["趋势轨道"] = [dp._result("二十日线平升", rising, f"二十日均价 {dp._fmt(m20)}，不低于前值的 99.8%")]
        up = [b["close"] > a["close"] for a, b in zip(bars[-9:-1], bars[-8:])]
        longest = max((len(list(g)) for yes, g in groupby(up) if yes), default=0)
        result["小阳线"] = [dp._result("相邻收盘连涨观察", longest >= 4,
                                   f"近八次最长连涨 {longest} 根，对照门槛 4 根，适用前收未核")]
        run = sum(1 for _ in takewhile(lambda i: bars[-i]["close"] > bars[-i-1]["close"],
                                       range(1, len(bars))))
        result["稳态上行"] = [dp._result("连续收涨", run >= 3, f"近 {len(bars)} 根中末段连涨 {run} 根，须至少 3 根"),
                              dp._result("站上平升二十日线", price > m20 and rising,
                                         f"收盘 {dp._fmt(price)}，二十日均价 {dp._fmt(m20)}")]
    if len(bars) >= 60 and all(b["amount"] and b["amount"] > 0 for b in bars[-6:]):
        from .reserve import _price_window
        last, avg, multiple, amplitude, gap = _price_window(bars)
        result["蓄势池"] = [
            dp._result("站上五日均线", last > avg, f"收盘 {last}，均价 {avg:.4f}"),
            dp._result("距二十日高点", gap >= 5, f"相距 {gap}%，须至少 5%"),
            dp._result("十日振幅", amplitude <= 25, f"振幅 {amplitude}%，须不超过 25%"),
            dp._result("成交额放大", multiple >= dp.F(6, 5), f"相对前五日均额 {multiple} 倍，分档 1.2、1.5"),
        ]
    from .wash_pool import research_setups
    if setups := research_setups(bars):
        result["洗盘观察"] = setups
    return result
