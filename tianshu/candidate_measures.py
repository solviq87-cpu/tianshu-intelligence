"""Point-in-time closing descriptors. No scoring, decisions or fitted parameters."""
from decimal import Context, Decimal, localcontext
from fractions import Fraction as F
from statistics import mean

from .facts import complete_traded_scope

VERSION = "close-observations-1"
SHORT = "缺连续21日同口径、无权益事件的已成交日线"
INDEX = "缺唯一、连续且当时可知的21日上证综指"
SCOPE = "成交名册或全批次成交事实不完整"


def _item(key, name, value, reason, unit="%"):
    text = None
    if value is not None:
        with localcontext(Context(prec=16)):
            number = Decimal(value.numerator) / value.denominator
            if abs(number.adjusted()) <= 200:
                text = str(number)
            else:
                reason = "超过研究量值精度范围"
    return dict(key=key, version=VERSION, name=name, value=text, unit=unit,
                reason=reason if text is None else None)


def _returns(prices):
    return [100 * (b / a - 1) for a, b in zip(prices, prices[1:])]


def _drawdown(prices):
    peak = prices[0]
    loss = 0
    for price in prices:
        peak = max(price, peak)
        loss = max(loss, 100 * (1 - price / peak))
    return loss


def stock(bars, comparison, row, indexes, receipt=None):
    # Collect one unique aligned index path per batch, even if this security
    # lacks a comparable adjustment series. No second lookup of past runs.
    path = comparison.get("shanghai_closes", [])[-21:]
    aligned = False
    if len(path) == 21 and all(p is not None and F(p) > 0 for _, p in path):
        aligned = [b["trade_date"] for b in bars] == [d for d, _ in path]
        indexes.add(tuple((day, F(p)) for day, p in path))
    trend = structure = position = risk = loss = reversal = None
    if (len(bars) == 21 and all(b["volume"] and b["action"] == "none" for b in bars)
            and all(b["prior"] == a["close"] for a, b in zip(bars, bars[1:]))):
        prices = [b["close"] for b in bars]
        trend = 100 * (prices[-1] / prices[0] - 1)
        structure = 100 * (mean(prices[-5:]) / mean(prices[-20:]) - 1)
        low = min(b["low"] for b in bars[-20:])
        high = max(b["high"] for b in bars[-20:])
        if high > low:
            position = 100 * (prices[-1] - low) / (high - low)
        risk = _drawdown(prices)
        changes = [b-a for a, b in zip(prices[-15:], prices[-14:])]
        if total := sum(map(abs, changes)):
            loss = 100 * sum(-v for v in changes if v < 0) / total
        returns = _returns(prices[-7:])
        reversal = returns[-1] - mean(returns[:-1])
    excess = None
    if trend is not None and aligned:
        excess = trend - 100 * (F(path[-1][1]) / F(path[0][1]) - 1)
    flow = None
    flows = comparison.get("main_inflows")
    amount = F(row["amount"]) if row.get("amount") is not None else 0
    direct = receipt is not None and receipt[0][-1] == "tdx"
    net = receipt[1] if direct else flows[-1][1] if flows else None
    if net is not None and amount > 0 and abs(F(net)) <= amount:
        flow = 100 * F(net) / amount
    fund = _item("flow", "资金强度 · 当日主力净额占成交额", flow, "缺同股当日主力净额或有效成交额")
    fund["version"] += "-tdx" if direct else "-order-estimate"
    return [
        _item("trend", "趋势 · 20日涨幅", trend, SHORT),
        _item("structure", "均线结构 · 短长均线偏离", structure, SHORT),
        _item("position", "位置 · 20日区间分位", position, SHORT if trend is None else "区间无振幅"),
        fund,
        _item("risk", "风险 · 最大回撤幅度", risk, SHORT),
        _item("loss", "超卖观察 · 14日下跌幅度占比", loss, SHORT if trend is None else "价格无变化"),
        _item("relative", "相对强度 · 超上证20日涨幅", excess, SHORT if trend is None else INDEX, "百分点"),
        _item("reversal", "反转观察 · 当日相对前五日回升", reversal, SHORT, "百分点"),
    ]


def finish(run, details, indexes):
    trend = risk = volatility = amount = breadth = None
    if len(indexes) == 1:
        prices = [price for _, price in next(iter(indexes))]
        trend = 100 * (prices[-1] / prices[0] - 1)
        risk = _drawdown(prices)
        returns = _returns(prices)
        center = mean(returns)
        variance = mean((v-center)**2 for v in returns)
        with localcontext(Context(prec=24)):
            volatility = F((Decimal(variance.numerator) / variance.denominator).sqrt())
    else:
        for detail in details:
            for item in detail["candidate_values"]:
                if item["key"] == "relative" and item["value"] is not None:
                    item.update(value=None, reason=INDEX)
    rows = run["rows"]
    if complete_traded_scope(run):
        breadth = F(100 * sum((F(r["price"]) > F(r["prior"])) - (F(r["price"]) < F(r["prior"]))
                              for r in rows), len(rows))
        if all(r.get("amount") is not None and F(r["amount"]) > 0 for r in rows):
            amount = sum(F(r["amount"]) for r in rows) / 100_000_000
    return [
        _item("index", "指数趋势 · 上证20日涨幅", trend, INDEX),
        _item("activity", "量能 · 当日名册成交额", amount, SCOPE, "亿元"),
        _item("drawdown", "市场风险 · 上证最大回撤幅度", risk, INDEX),
        _item("volatility", "波动率 · 上证20日收益总体标准差", volatility, INDEX),
        _item("sentiment", "情绪 · 涨跌家数差占比", breadth, SCOPE),
    ]
