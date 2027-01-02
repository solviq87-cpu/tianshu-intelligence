"""Research hypotheses. No influence on the daily score or signal authority.

Predicates audited against V6_BO at 9afcee50a5de318aa48b6bfa10e152120ec534f1:
strategies/{research36,research-playbooks,extended-factor-pack,public-research-factors}.json,
src/strategy/{research36,historical-indicators,research36-observation,
research-playbook-engine,extended-factor-engine,public-factor-features}.js.
"""

from datetime import timedelta
from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
from fractions import Fraction
from math import isfinite

from contracts.observation import parse_timestamp, validate_observation
from tools.verify_daily import CHINA
from .market import _percent
from .strategy import observed_volume_ratio


# A condition is a bound, a closed interval, or a boolean observation. No totals,
# synthetic defaults, or parameter overrides are accepted from callers.
_RULES = (
    ("均线多头", "ma5_over_10 > 1", "ma10_over_20 > 1", "close_over_20 >= 1"),
    ("平台突破", "close_over_prior_20_high > 1", "volume_ratio >= 1.5"),
    ("趋势回踩", "ma5_over_10 > 1", "ma10_over_20 > 1", "close_over_10 1 1.03", "volume_ratio <= 1"),
    ("阶段新高", "close_over_prior_60_high > 1", "volume_ratio >= 1.2"),
    ("MACD转强", "macd_hist > 0", "prior_macd_hist <= 0", "close_over_20 >= 1"),
    ("布林带突破", "close_over_upper_band > 1", "band_width_ratio >= 1.1"),
    ("二次启动", "prior_breakout_retest_held is true", "close_over_prior_5_high > 1", "volume_ratio >= 1.2"),
    ("量价齐升", "daily_return_pct > 0", "volume_ratio >= 1.5"),
    ("板块共振", "relative_return_20_pct > 0", "sector_relative_return_20_pct > 0", "sector_breadth_pct >= 60"),
    ("相对强弱RS", "relative_return_20_pct > 5", "relative_return_60_pct > 0"),
    ("换手承接", "turnover_pct 3 15", "close_location >= 0.7", "daily_return_pct > 0"),
    ("资金持续性", "positive_flow_days >= 3", "flow_coverage_days >= 5", "net_flow_5 > 0"),
    ("筹码突破", "chip_resistance_broken is true", "volume_ratio >= 1.5"),
    ("首板", "limit_streak = 1", "sealed_at_close is true", "seal_turnover_ratio >= 0.05"),
    ("首板回踩", "days_since_first_board 1 3", "first_board_low_held is true", "volume_ratio <= 1"),
    ("一进二", "prior_limit_streak = 1", "auction_return_pct 1 6", "auction_turnover_ratio >= 0.05"),
    ("弱转强", "prior_weak_close is true", "auction_return_pct 1 6", "open_support_confirmed is true"),
    ("反包", "prior_daily_return_pct < 0", "close_over_prior_high > 1", "volume_ratio >= 1.2"),
    ("龙头分歧承接", "leader_rank = 1", "sector_relative_return_20_pct > 0", "divergence_support_held is true"),
    ("竞价确认", "auction_return_pct 1 5", "auction_turnover_ratio >= 0.05", "auction_final is true"),
    ("尾盘确认", "minutes_to_close 1 15", "close_location >= 0.8", "daily_return_pct > 0"),
    ("ROE质量", "roe_pct >= 12", "roe_prior_year_pct >= 10", "debt_assets_pct <= 60"),
    ("现金流质量", "operating_cash_to_profit >= 1", "free_cashflow > 0"),
    ("估值成长", "earnings_growth_pct >= 15", "pe 0.01 40", "peg 0.01 1.5"),
    ("红利低波", "dividend_yield_pct >= 3", "volatility_percentile <= 30", "payout_pct 0 80"),
    ("盈利加速", "earnings_growth_pct >= 15", "earnings_growth_acceleration_pct > 0", "revenue_growth_pct > 0"),
    ("景气龙头", "industry_growth_pct > 0", "industry_revenue_rank 1 3", "roe_pct >= 10"),
    ("业绩公告", "earnings_surprise_pct > 0", "earnings_growth_pct > 0", "announcement_verified is true"),
    ("回购进展", "repurchase_executed_pct > 0", "repurchase_plan_active is true"),
    ("新闻事件", "news_polarity > 0", "news_original_verified is true", "news_retracted is false"),
    ("龙虎榜观察", "lhb_net_buy > 0", "lhb_institution_net_buy > 0"),
    ("行业轮动", "sector_relative_return_20_pct > 0", "sector_strength_change > 0", "sector_breadth_pct >= 60"),
    ("ETF联动", "etf_flow_5 > 0", "etf_relative_return_20_pct > 0", "membership_verified is true"),
    ("超跌修复", "drawdown_20_pct <= -15", "rsi14 20 40", "daily_return_pct > 0"),
    ("多因子共振", "quality_percentile >= 70", "momentum_percentile >= 70", "valuation_percentile >= 50"),
    ("环境自适应", "regime_agreement is true", "regime_evidence_complete is true", "ensemble_score >= 70"),
)

_UNITS = {
    "CNY": "macd_hist prior_macd_hist net_flow_5 free_cashflow lhb_net_buy lhb_institution_net_buy etf_flow_5",
    "score": "sector_strength_change rsi14 ensemble_score",
    "polarity": "news_polarity",
    "rank": "leader_rank industry_revenue_rank",
    "trading-days": "positive_flow_days flow_coverage_days limit_streak prior_limit_streak days_since_first_board",
    "minutes": "minutes_to_close",
}
# The legacy weights are tenths, never formal strategy weights. These scores
# have no raw-price substitute. Use only their own dated stock observations.
_EXTENDED = {
    "sectorHeatScore": ("板块热度", 13), "leaderStrengthScore": ("龙头辨识度", 13),
    "auctionQualityScore": ("竞价质量", 12), "sealQualityScore": ("封板质量", 12),
    "resealScore": ("炸板回封", 9), "promotionScore": ("连板晋级质量", 11),
    "moneyPersistenceScore": ("资金持续性", 12), "chipConcentrationScore": ("筹码集中度", 8),
    "overheadSupplyScore": ("上方抛压安全度", 8), "roeQualityScore": ("盈利质量", 10),
    "cashflowQualityScore": ("现金流质量", 10), "valuationSafetyScore": ("估值安全度", 8),
    "marketBreadthScore": ("市场广度", 10), "sentimentCycleScore": ("情绪周期", 10),
    "lowVolatilityScore": ("低波动稳健度", 8),
}
_POINT_SCORES = {name: label for name, (label, _) in _EXTENDED.items()} | {"fundFlowScore": "资金强度"}
RESEARCH_FIELDS = {field: unit for unit, keys in _UNITS.items() for field in keys.split()}
RESEARCH_FIELDS.update(dict.fromkeys(_POINT_SCORES, "score"))
for _, *conditions in _RULES:
    for condition in conditions:
        field, op, bound = condition.split()
        RESEARCH_FIELDS.setdefault(field, "boolean" if op == "is" else "percent" if field.endswith("_pct")
                                    else "percentile" if field.endswith("_percentile") else "ratio")


_LABELS = {
    "ma5_over_10": "五日均线/十日均线", "ma10_over_20": "十日均线/二十日均线",
    "close_over_20": "收盘/二十日均线", "close_over_10": "收盘/十日均线",
    "close_over_prior_20_high": "收盘/前二十日最高", "close_over_prior_60_high": "收盘/前六十日最高",
    "close_over_prior_5_high": "收盘/前五日最高", "close_over_prior_high": "收盘/昨日最高",
    "volume_ratio": "成交量/前五日均量", "macd_hist": "MACD柱", "prior_macd_hist": "前日MACD柱",
    "close_over_upper_band": "收盘/布林上轨", "band_width_ratio": "带宽比", "daily_return_pct": "收涨幅度",
    "prior_breakout_retest_held": "突破后回踩有效", "relative_return_20_pct": "二十日相对涨幅",
    "relative_return_60_pct": "六十日相对涨幅", "sector_relative_return_20_pct": "板块二十日相对涨幅",
    "sector_breadth_pct": "板块宽度", "turnover_pct": "换手率", "close_location": "收盘区间位置",
    "positive_flow_days": "截至当日连续净流入日数", "flow_coverage_days": "资金覆盖日数", "net_flow_5": "五日净流入",
    "chip_resistance_broken": "突破筹码压力", "limit_streak": "连板数", "sealed_at_close": "收盘封板",
    "seal_turnover_ratio": "封成比", "days_since_first_board": "距首板交易日", "first_board_low_held": "守首板低点",
    "prior_limit_streak": "前日连板数", "auction_return_pct": "竞价涨幅", "auction_turnover_ratio": "竞价成交比",
    "prior_weak_close": "前日弱收", "open_support_confirmed": "开盘承接确认", "prior_daily_return_pct": "前日涨幅",
    "leader_rank": "龙头排名", "divergence_support_held": "分歧承接有效", "auction_final": "竞价完成",
    "minutes_to_close": "距收盘分钟数", "roe_pct": "净资产收益率", "roe_prior_year_pct": "上年净资产收益率",
    "debt_assets_pct": "资产负债率", "operating_cash_to_profit": "经营现金流/利润", "free_cashflow": "自由现金流",
    "earnings_growth_pct": "盈利增速", "pe": "市盈率", "peg": "市盈率增长比", "dividend_yield_pct": "股息率",
    "volatility_percentile": "波动率百分位", "payout_pct": "派息率", "earnings_growth_acceleration_pct": "盈利增速变化",
    "revenue_growth_pct": "营收增速", "industry_growth_pct": "行业增速", "industry_revenue_rank": "行业营收排名",
    "earnings_surprise_pct": "业绩超预期幅度", "announcement_verified": "公告已核实",
    "repurchase_executed_pct": "回购执行比例", "repurchase_plan_active": "回购计划有效",
    "news_polarity": "新闻情感方向", "news_original_verified": "新闻原文已核实", "news_retracted": "新闻已撤回",
    "lhb_net_buy": "龙虎榜净买额", "lhb_institution_net_buy": "龙虎榜机构净买额",
    "sector_strength_change": "板块强度变化", "etf_flow_5": "ETF五日净流入", "etf_relative_return_20_pct": "ETF二十日相对涨幅",
    "membership_verified": "成分股身份已核实", "drawdown_20_pct": "距二十日最高收盘涨跌", "rsi14": "十四日RSI",
    "quality_percentile": "质量百分位", "momentum_percentile": "动量百分位", "valuation_percentile": "估值百分位",
    "regime_agreement": "环境判断一致", "regime_evidence_complete": "环境证据完整", "ensemble_score": "组合分",
}


def _explain(rule):
    field, op, bound = rule.split()
    label = _LABELS[field]
    if op == "is":
        return label + ("须为是" if bound == "true" else "须为否")
    unit = {"percent": "%", "CNY": "元"}.get(RESEARCH_FIELDS[field], "")
    if op in (">", ">=", "<", "<=", "="):
        return f"{label} {op} {bound}{unit}"
    return f"{label}在 {op}–{bound}{unit} 之间（含边界）"


_OPENING = ("一进二", "弱转强", "竞价确认")
_AUCTION_FIELDS = frozenset(r.split()[0] for name, *rules in _RULES if name in _OPENING for r in rules)


def research_start(field, close):
    if isinstance(field, str) and field in _AUCTION_FIELDS:
        return close.astimezone(CHINA).replace(hour=9, minute=25)
    if isinstance(field, str) and field in _POINT_SCORES:
        return close.astimezone(CHINA).replace(hour=0)
    return close


def _maximum_age(name, field):
    if name in _OPENING or name == "尾盘确认":
        return timedelta(seconds=15)
    if name in ("ROE质量", "现金流质量", "估值成长", "红利低波", "盈利加速", "景气龙头", "业绩公告", "回购进展"):
        return timedelta(days=550 if field == "roe_prior_year_pct" else 120)
    return timedelta(days=3)


def _numeric(value):
    if type(value) not in (Decimal, int):
        return False
    number = Decimal(value)
    return number.is_finite() and abs(number.as_tuple().exponent) <= 256 and number.adjusted() <= 256


def _valid(value, field):
    unit = RESEARCH_FIELDS[field]
    if unit == "boolean":
        return type(value) is bool
    if not _numeric(value):
        return False
    if unit in ("rank", "trading-days"):
        return value == int(value) and int(unit == "rank") <= value < 2**53
    if unit == "percentile" or field in _POINT_SCORES or field in ("sector_breadth_pct", "rsi14", "ensemble_score"):
        return 0 <= value <= 100
    if field == "sector_strength_change":
        return -100 <= value <= 100
    if field == "close_location":
        return 0 <= value <= 1
    if unit == "polarity":
        return -1 <= value <= 1
    if unit == "minutes" or field in ("turnover_pct", "volume_ratio", "seal_turnover_ratio", "auction_turnover_ratio"):
        return value >= 0
    return True


def research_evidence(packets, entity_id, trade_date, as_of):
    """Supplement the pipeline's same-batch and permission checks for bound packets."""
    if not isinstance(packets, list) or len(packets) > len(RESEARCH_FIELDS):
        raise ValueError("研究分项证据须为按字段去重的数组")
    evidence = {}
    for packet in packets:
        validate_observation(packet)
        p = packet["payload"]
        if (packet["quality"] != "available" or packet["entity_id"] != entity_id
                or set(p) != {"entity_id", "trade_date", "batch_id", "known_at", "upstream",
                              "evidence_ref", "field", "unit", "value", "observed_at", "recorded_at"}
                or p["entity_id"] != entity_id or p["trade_date"] != trade_date):
            raise ValueError("研究分项未绑定当日同股证据")
        field = p["field"]
        if (not isinstance(field, str) or field not in RESEARCH_FIELDS or field in evidence
                or p["unit"] != RESEARCH_FIELDS[field] or not _valid(p["value"], field)):
            raise ValueError("研究分项字段、单位、范围或唯一性不符")
        if not all(isinstance(p[k], str) and p[k].strip() and p[k].isprintable()
                   for k in ("batch_id", "upstream", "evidence_ref")):
            raise ValueError("研究分项缺少批次、上游或凭据")
        observed = parse_timestamp(p["observed_at"])
        if not (observed <= parse_timestamp(packet["source_time"]) <= parse_timestamp(p["known_at"])
                <= parse_timestamp(p["recorded_at"]) <= as_of):
            raise ValueError("研究原始、来源、可知、记录或判定时点冲突")
        evidence[field] = (p["value"], observed)
    if "positive_flow_days" in evidence:
        streak = evidence["positive_flow_days"][0]
        if ("flow_coverage_days" in evidence and streak > evidence["flow_coverage_days"][0]
                or streak >= 5 and "net_flow_5" in evidence and evidence["net_flow_5"][0] <= 0):
            raise ValueError("连续净流入日数与有效覆盖或五日净额冲突")
    return evidence


def _indicator(x):
    # Published technical features have four decimals. Match binary64 toFixed.
    if not isfinite(x):
        raise ValueError("研究指标超出范围")
    return Decimal.from_float(x).quantize(Decimal(".0001"), context=Context(prec=300, rounding=ROUND_HALF_UP))


def _traded_for_indicators(bar):
    """Verified positive SZSE lots establish trading, never an exact share count."""
    if bar["volume"] is not None:
        return bar["volume"] > 0
    return bar.get("_verified_lots") is True and bar.get("amount") is not None and bar["amount"] > 0


def _price_indicators(bars, price):
    """Supply the same research fields as dated observations, each on its own window."""
    # Only the two consecutive MACD values need 27 complete candles. A gap
    # invalidates every window crossing it. Never skip a day to fill a gap.
    if not 10 <= len(bars) <= 5000:
        return {}
    start = next((i + 1 for i in range(len(bars) - 1, -1, -1) if not _traded_for_indicators(bars[i])), 0)
    if len(bars) - start < 10:
        return {}
    data = [float(b["close"]) for b in bars[start:]]
    result = {}
    ma5, ma10 = _indicator(sum(data[-5:]) / 5), _indicator(sum(data[-10:]) / 10)
    if min(ma5, ma10) > 0:
        result["ma5_over_10"] = Fraction(ma5) / Fraction(ma10)
        result["close_over_10"] = price / Fraction(ma10)
    if len(data) >= 15:
        moves = [b - a for a, b in zip(data[-15:-1], data[-14:])]
        up, down = sum(max(m, 0.0) for m in moves), sum(max(-m, 0.0) for m in moves)
        rsi = 100 - 100 / (1 + up / down) if down else (100.0 if up else 50.0)
        result["rsi14"] = _indicator(rsi)
    if len(data) >= 20:
        mean = sum(data[-20:]) / 20
        ma20 = _indicator(mean)
        if min(ma10, ma20) > 0:
            result["ma10_over_20"] = Fraction(ma10) / Fraction(ma20)
            result["close_over_20"] = price / Fraction(ma20)
        band = mean + 2 * (sum((v - mean)**2 for v in data[-20:]) / 20)**0.5
        if band > 0:
            result["close_over_upper_band"] = price / Fraction(band)
        result["drawdown_20_pct"] = 100 * (price / max(b["close"] for b in bars[-20:]) - 1)
    if len(data) < 27 or start:
        return result
    fast = slow = data[0]
    signal = hist = 0
    for value in data:
        fast = 2 * value / 13 + (1 - 2 / 13) * fast
        slow = 2 * value / 27 + (1 - 2 / 27) * slow
        diff = fast - slow
        signal = 2 * diff / 10 + (1 - 2 / 10) * signal
        previous, hist = hist, 2 * (diff - signal)
    result.update(macd_hist=_indicator(hist), prior_macd_hist=_indicator(previous))
    return result


def _traded_price_window(bars):
    """Price-only windows can use verified positive turnover without exact shares.

    The native SZSE close reports lots rather than exact shares. Its verified
    positive turnover proves trading, but never provides an exact volume ratio.
    An explicit zero share count or an absent count AND absent turnover is not
    a traded price-window observation.
    """
    return bool(bars) and all(
        b["volume"] > 0 if b["volume"] is not None else
        b.get("amount") is not None and b["amount"] > 0
        for b in bars)


def _technical(bars):
    # Range, prior highs and volume do not depend on the MACD warm-up.
    if not bars:
        return {}
    result = {}
    now = bars[-1]
    price = Fraction(now["close"])
    if now.get("pct") is not None:
        result["daily_return_pct"] = now["pct"]
    if now["high"] > now["low"]:
        result["close_location"] = (price - now["low"]) / (now["high"] - now["low"])
    if len(bars) >= 2:
        before = bars[-2]
        result.setdefault("daily_return_pct", 100 * (price / before["close"] - 1))
        result["close_over_prior_high"] = price / before["high"]
        if len(bars) >= 3:
            result["prior_daily_return_pct"] = 100 * (Fraction(before["close"]) / bars[-3]["close"] - 1)
    for n in (5, 20, 60):
        # A recorded but untraded/missing-volume session is not a traded
        # platform or high. Only invalidate the windows that cross that gap.
        if len(bars) > n and _traded_price_window(bars[-n-1:]):
            result[f"close_over_prior_{n}_high"] = price / max(b["high"] for b in bars[-n-1:-1])
    if len(bars) >= 6 and all(b["volume"] and b.get("action", "none") == "none" for b in bars[-6:]):
        result["volume_ratio"] = _indicator(observed_volume_ratio(bars, research=True))
    result.update(_price_indicators(bars, price))
    return result


def _prior_setup(bars):
    """Same closed bars as the existing 36 rules. Never use today as a retest."""
    if len(bars) < 21 or not _traded_price_window(bars[-21:]):
        return {}

    def width_squared(window):
        # Squared population deviation divided by the squared mean. The
        # Bollinger factor of four cancels in the ratio of successive widths.
        prices = [Fraction(b["close"]) for b in window]
        return 20 * sum(p * p for p in prices) / sum(prices)**2 - 1

    result = {}
    previous = width_squared(bars[-21:-1])
    if previous > 0:
        squared = width_squared(bars[-20:]) / previous
        with localcontext(Context(prec=34, rounding=ROUND_HALF_UP)):
            result["band_width_ratio"] = (Decimal(squared.numerator) / squared.denominator).sqrt()
    p = bars[-2]
    if p["high"] > p["low"]:
        result["prior_weak_close"] = (p["close"] <= bars[-3]["close"]
                                      and 20 * (p["close"] - p["low"]) <= 7 * (p["high"] - p["low"]))

    if len(bars) >= 36 and _traded_price_window(bars[-36:]):
        held = False
        for i in range(len(bars) - 2, len(bars) - 12, -1):
            level = max(b["high"] for b in bars[i-20:i])
            if bars[i]["close"] > level:
                retest = bars[i+1:-1]
                held = (any(b["low"] <= level for b in retest)
                        and all(b["close"] >= level for b in retest))
                break
        result["prior_breakout_retest_held"] = held
    return result


def _aligned_values(bars, series, n, *, index=False):
    """Only join on the exact last n sessions. No skipping a hole or a halt."""
    if series is None:
        return None
    if not isinstance(series, (tuple, list)) or len(series) > 120:
        raise ValueError("研究资金或指数序列格式或长度不符")
    if min(len(bars), len(series)) < n:
        return None
    values = []
    for bar, item in zip(bars[-n:], series[-n:]):
        if not isinstance(item, (tuple, list)) or len(item) != 2 or item[0] != bar["trade_date"]:
            raise ValueError("研究资金或指数与日线交易日不一致")
        value = item[1]
        if value is None:
            continue
        if not _numeric(value) or index and value <= 0:
            raise ValueError("主力净额须为实际金额，上证综指收盘点位须为正")
        if _traded_for_indicators(bar):
            values.append(Fraction(value))
    return values if len(values) == n else None


def _market_comparisons(bars, main_inflows, shanghai_closes):
    """Caller binds same-stock CNY order-size estimates and Shanghai index closes."""
    result = {}
    flows = _aligned_values(bars, main_inflows, 5)
    if flows is not None:
        streak = 0
        for value in reversed(flows):
            if value <= 0:
                break
            streak += 1
        result.update(positive_flow_days=streak, flow_coverage_days=5, net_flow_5=sum(flows))
    for n in (20, 60):
        index = _aligned_values(bars, shanghai_closes, n + 1, index=True)
        if index is not None:
            stock = Fraction(bars[-1]["close"]) / Fraction(bars[-n-1]["close"])
            result[f"relative_return_{n}_pct"] = 100 * (stock - index[-1] / index[0])
    return result


def _check(rule, value):
    _, op, bound = rule.split()
    if op == "is":
        return value is (bound == "true")
    n = Decimal(bound)
    if op in (">", ">=", "<", "<=", "="):
        return {">": value > n, ">=": value >= n, "<": value < n, "<=": value <= n, "=": value == n}[op]
    return Decimal(op) <= value <= n


def _timed_fields(row, bars, proofs, day, frames):
    """Replay only receipts frozen at the appropriate point. Never borrow closing indicators."""
    if not frames:
        return {}, {}
    opening, late = {}, {}
    close = parse_timestamp(day + "T15:00:00+08:00")
    prior = Fraction(row["prior"])
    if frame := frames.get("matched"):
        source, at = frame["source"], frame["at"]
        price = Fraction(frame["price"])
        if not bars or price == bars[-1]["open"]:
            opening = dict(auction_return_pct=(100 * (price / prior - 1), source), auction_final=(True, source))
            for packet in proofs:
                p = packet["payload"]
                field = p["field"]
                observed = parse_timestamp(p["observed_at"])
                if (field not in _AUCTION_FIELDS or observed < source or parse_timestamp(p["recorded_at"]) > at
                        or parse_timestamp(packet["received_time"]) > at):
                    continue
                if field in opening:
                    if opening[field][0] != p["value"]:
                        opening = {}
                        break
                else:
                    opening[field] = p["value"], observed
    if frame := frames.get("trade"):
        source = frame["source"]
        price, high, low = (Fraction(frame[k]) for k in ("price", "high", "low"))
        if low <= price <= high and low < high and (not bars or bars[-1]["low"] <= low < high <= bars[-1]["high"]):
            minutes = Fraction((close - source) // timedelta(microseconds=1), 60_000_000)
            late = dict(minutes_to_close=(minutes, source), close_location=((price - low) / (high - low), source),
                        daily_return_pct=(100 * (price / prior - 1), source))
    return opening, late


def _score_observations(proofs, day, through, *, recent=False):
    """Read the raw as-known scores. Receipt time cannot refresh a measurement."""
    start = parse_timestamp(day + "T00:00:00+08:00")
    scores = {}
    for packet in proofs:
        p = packet["payload"]
        key = p["field"]
        if key not in _POINT_SCORES and not (recent and key == "ensemble_score"):
            continue
        observed = parse_timestamp(p["observed_at"])
        if (not start <= observed <= through or parse_timestamp(p["recorded_at"]) > through
                or parse_timestamp(packet["received_time"]) > through
                or observed != parse_timestamp(packet["source_time"])
                or recent and through - observed > timedelta(minutes=15)):
            continue
        scores[key] = p["value"]
    return scores


def extended_observations(proofs, day, cutoff):
    """Research projection on already validated packets. No eligibility or ranking authority."""
    if not any(p["payload"]["field"] in _EXTENDED for p in proofs):
        return None
    scores = _score_observations(proofs, day, cutoff, recent=True)
    values, missing, total, weight = [], [], Fraction(0), 0
    for field, (name, units) in _EXTENDED.items():
        if field not in scores:
            missing.append(name)
            continue
        value = scores[field]
        total += units * Fraction(value)
        weight += units
        values.append(dict(name=name, score=str(value), weight=f"{units / 10:.1f}"))

    def rounded(number):
        # Scores are nonnegative and bounded by 100. Compare the half-cent
        # before display conversion, including under a low ambient precision.
        cents = (number * 100 + Fraction(1, 2)) // 1
        return f"{cents // 100}.{cents % 100:02d}"

    average = rounded(total / weight) if weight else None
    # The pre-existing research baseline must have its own point-in-time
    # evidence. Never extract a number from the daily decision's explanation.
    baseline = scores.get("ensemble_score")
    comparison = None
    if baseline is not None and len(values) >= 6:
        comparison = rounded((4 * Fraction(baseline) + Fraction(average)) / 5)
    return dict(values=values, missing=missing, average=average, version="1.0.0",
                baseline=str(baseline) if baseline is not None else None, comparison=comparison)


_PLAYBOOK_RISKS = {
    "平台放量突破": "防假突破", "多头趋势缩量回踩": "注意趋势反转",
    "动量加速": "高风险，追高后可能急跌", "低波动与质量共振": "留意财报滞后",
    "首板质量": "高风险，收在涨停价不证明封单可成交",
    "一进二承接": "高风险，隔夜跳空或无法成交", "二进三强弱": "高风险，连板波动大",
    "炸板回封": "高风险，分项评分不能替代分时回封过程",
    "板块龙头共振": "高风险，题材可能迅速退潮", "资金持续性": "注意资金统计口径差异",
}


def public_observations(bars):
    """Twenty changes on 21 complete bars already matched to one comparable basis.

    These measurements have no approved direction, threshold or score. All five
    are invariant to constant price and share scaling. Turnover stays in CNY.
    """
    if len(bars) != 21 or any(b["action"] != "none" or not b["volume"] for b in bars):
        return dict(reason="需要连续 21 个交易日的完整同口径量价，逐日核对权益事件。")
    prices = [b["close"] for b in bars]
    shares = [b["volume"] for b in bars]
    cash = [b["amount"] for b in bars[1:]]
    returns = [p / q - 1 for p, q in zip(prices[1:], prices)]
    relatives = [v / u for v, u in zip(shares[1:], shares)]
    weighted = [abs(r) * v for r, v in zip(returns, shares[1:])]

    def balance(levels):
        distance = sum(abs(q - p) for p, q in zip(levels, levels[1:]))
        return (levels[-1] - levels[0]) / distance if distance else None

    def decimal(x):
        return Decimal(x.numerator) / x.denominator

    values = []

    def add(key, name, value, reason, unit="比值"):
        if isinstance(value, Fraction):
            value = decimal(value)
        values.append(dict(key=key, name=name, unit=unit,
                           value=format(value, ".16g") if value is not None else None,
                           reason=reason if value is None else None))

    with localcontext(Context(prec=50)):
        correlation = dispersion = illiquidity = None
        # Check exact ratios before logarithms. Equal inputs otherwise leave
        # small rounding residuals that look like real cross-movement.
        if len(set(returns)) > 1 and len(set(relatives)) > 1:
            center = sum(returns) / 20
            x = [decimal(v - center) for v in returns]
            logs = [decimal(1 + v).ln() for v in relatives]
            mean_log = sum(logs) / 20
            y = [v - mean_log for v in logs]
            norm = (sum(v*v for v in x) * sum(v*v for v in y)).sqrt()
            if norm:
                raw = sum(a*b for a, b in zip(x, y)) / norm
                correlation = min(Decimal(1), max(Decimal(-1), raw))
        average = sum(weighted) / 20
        if average:
            dispersion = decimal(sum((w / average - 1)**2 for w in weighted) / 19).sqrt()
        if all(a and a > 0 for a in cash):
            illiquidity = sum(abs(r) / a for r, a in zip(returns, cash)) / 20
        add("qlib_cord20", "收益与量变相关", correlation, "收益率或相邻成交量比无变化", "相关系数")
        add("qlib_vsumd20", "成交量增减平衡", balance(shares), "成交量无变化")
        add("qlib_wvma20", "量加权绝对收益离散度", dispersion, "量加权绝对收益均值为零")
        add("amihud_illiq20_rmb", "人民币成交额非流动性", illiquidity, "缺实际人民币成交额", "每元")
        add("qlib_sumd20", "有向价格路径效率", balance(prices), "价格路径长度为零")
    return dict(first_date=bars[0]["trade_date"], last_date=bars[-1]["trade_date"], values=values)


def block_playbooks(patterns, reason):
    """Keep observed conditions, but exclude vetoed playbooks from candidate hits."""
    for item in patterns:
        if item["group"] != "研究战法" or item.get("risk_blocked"):
            continue
        item.update(hit=None, observed_hit=item["hit"], risk_blocked=True)
        observed = "原条件满足，" if item["observed_hit"] else ""
        item["reasons"].insert(0, f"{observed}{reason}，不能列作研究候选")


def _playbooks(row, bars, technical, proofs, day, streak):
    """Ten original research hypotheses, separate from the 36 rules and five families."""
    ready = (len(bars) >= 27 and all(b["volume"] for b in bars[-27:])
             and {"macd_hist", "volume_ratio", "ma5_over_10", "ma10_over_20", "close_over_10", "rsi14"}
             <= technical.keys())
    results = []

    def add(name, tests, *reasons, needs_bars=True):
        if needs_bars and not ready:
            hit, reasons = None, ("缺连续 27 根同口径完整日线及指标",)
        else:
            hit = None if None in tests else all(tests)
        item = dict(group="研究战法", name=name, hit=hit, reasons=list(reasons))
        if hit:
            item["reasons"].append(_PLAYBOOK_RISKS[name])
        results.append(item)

    if ready:
        price = bars[-1]["close"]
        highest = max(b["close"] for b in bars[-21:-1])
        ratio = technical["volume_ratio"]
        fast = technical["ma5_over_10"] > 1
        pullback = 1 <= technical["close_over_10"] <= technical["ma5_over_10"] * Fraction(103, 100)
        hist, rsi = technical["macd_hist"], technical["rsi14"]
        with localcontext(Context(prec=15)):
            def shown(v):
                return str(Decimal(v.numerator) / v.denominator)

            ma10 = price / technical["close_over_10"]
            ma5 = ma10 * technical["ma5_over_10"]
            ma20 = ma10 / technical["ma10_over_20"]
            prices = f"收盘 {shown(price)} 元须高于前二十日最高收盘 {shown(highest)} 元"
            levels = f"五、十、二十日线 {shown(ma5)}、{shown(ma10)}、{shown(ma20)} 元须依次递减"
        add("平台放量突破", [price > highest, ratio >= Decimal("1.5")],
            f"{prices}，量比 {ratio} 须不低于 1.5")
        add("多头趋势缩量回踩", [fast, technical["ma10_over_20"] > 1, pullback, ratio < 1],
            f"{levels}，收盘介于十日线与五日线的 1.03 倍之间，量比 {ratio} 须低于 1")
        add("动量加速", [fast, hist > 0, 55 <= rsi <= 80],
            f"五日线须高于十日线，MACD 柱 {hist} 须为正，十四日 RSI {rsi} 须在 55 至 80 之间")
    else:
        for name in ("平台放量突破", "多头趋势缩量回踩", "动量加速"):
            add(name, [])

    scores = _score_observations(proofs, day, parse_timestamp(day + "T15:00:00+08:00"))
    for name, level, checks in (
        ("低波动与质量共振", None, (("lowVolatilityScore", 70), ("roeQualityScore", 65))),
        ("首板质量", 1, (("sealQualityScore", 70),)),
        ("一进二承接", 1, (("auctionQualityScore", 65), ("sectorHeatScore", 65))),
        ("二进三强弱", 2, (("auctionQualityScore", 70), ("promotionScore", 70))),
        ("炸板回封", None, (("resealScore", 70), ("sealQualityScore", 70))),
        ("板块龙头共振", None, (("leaderStrengthScore", 75), ("sectorHeatScore", 70))),
        ("资金持续性", None, (("moneyPersistenceScore", 70), ("fundFlowScore", 65))),
    ):
        tests, reasons = [], []
        if level:
            tests.append(streak == level if streak is not None else None)
            reasons.append(f"截至当日收盘须为 {level} 板，" + ("缺证" if streak is None else f"实核 {streak} 板"))
        for field, minimum in checks:
            value = scores.get(field)
            tests.append(value >= minimum if value is not None else None)
            reasons.append(f"{_POINT_SCORES[field]} ≥ {minimum} 分，" + (
                "缺收盘前可知的当日分项" if value is None else f"实报 {value} 分"))
        add(name, tests, *reasons, needs_bars=level is not None or name == "低波动与质量共振")
    if row.get("status") == "blocked" or (bars and bars[-1]["volume"] == 0):
        block_playbooks(results, "原判风险拦截或无成交")
    return results


def research(row, bars, proofs, day, cutoff, *, main_inflows=None, shanghai_closes=None, raw_ratio=None,
             industry_counts=None, closing_board=None, frames=None, price_streak=None):
    """Return experimental checks only. Missing evidence supersedes a partial score."""
    data = research_evidence(proofs, row["entity_id"], day, cutoff)
    opening, late = _timed_fields(row, bars, proofs, day, frames)
    observed = parse_timestamp(row["source_time"])
    if observed > cutoff:
        raise ValueError("日线时刻晚于研究判定")
    if ("limit_streak" in data and "sealed_at_close" in data
            and (data["limit_streak"][0] > 0) != data["sealed_at_close"][0]):
        raise ValueError("研究连板与封板证据冲突")
    # An action starts a new unadjusted price basis. Today's own range remains usable.
    for i in range(len(bars) - 1, 0, -1):
        if bars[i].get("action", "none") != "none":
            bars = bars[i:]
            break
    computed = _technical(bars)
    if closing_board is not None:
        if price_streak is not None and price_streak != closing_board["streak"]:
            raise ValueError("连板收盘价序列与当日收盘封板原件冲突")
        price_streak = closing_board["streak"]
    playbooks = _playbooks(row, bars, computed, proofs, day, price_streak)
    if closing_board is not None:
        computed.update(limit_streak=closing_board["streak"], sealed_at_close=closing_board["streak"] > 0,
                        seal_turnover_ratio=closing_board["ratio"])
    if raw_ratio is not None:
        if ("volume_ratio" in computed and observed_volume_ratio(bars) != raw_ratio
                or "volume_ratio" in data and data["volume_ratio"][0] != raw_ratio
                and data["volume_ratio"][0] != computed.get("volume_ratio")):
            raise ValueError("研究量比与同股日线原件冲突")
        computed.setdefault("volume_ratio", raw_ratio)
    computed.update(_prior_setup(bars))
    # A scalar supplement cannot establish a traded window across an observed
    # no-trade/missing-price-volume entry. Keep independent shorter rules.
    fields = [(n + 1, f"close_over_prior_{n}_high") for n in (5, 20, 60)]
    fields += [(21, "band_width_ratio"), (21, "prior_weak_close"),
               (36, "prior_breakout_retest_held")]
    for size, field in fields:
        if bars and not _traded_price_window(bars[-size:]):
            data.pop(field, None)
    comparisons = _market_comparisons(bars, main_inflows, shanghai_closes)
    if "flow_coverage_days" in comparisons:
        # Compare only the five days we actually observed. Do not claim a
        # sixth day because an external study covers a longer interval.
        for field in ("positive_flow_days", "flow_coverage_days"):
            if field in data:
                data[field] = (min(data[field][0], 5), data[field][1])
    computed.update(comparisons)
    if industry_counts is not None:
        up, size = industry_counts
        if type(up) is not int or type(size) is not int or not 0 <= up <= size or not size:
            raise ValueError("行业宽度须有完整的上涨家数和成分分母")
        computed["sector_breadth_pct"] = Fraction(100 * up, size)
    if row.get("turnover") is not None:
        computed["turnover_pct"] = Decimal(row["turnover"])
    for field, value in computed.items():
        if (field in data and value != data[field][0]
                and not (field == "volume_ratio" and observed_volume_ratio(bars) == data[field][0])
                and not (field == "sector_breadth_pct" and Decimal(_percent(value / 100)) == data[field][0])):
            raise ValueError("研究分项与冻结行情计算值冲突")
        data[field] = (value, observed)
    return _evaluate_rules(data, cutoff, opening, late, frames, comparisons, industry_counts,
                           closing_board) + playbooks


def _evaluate_rules(data, cutoff, opening, late, frames, comparisons, industry_counts, closing_board):
    results = []
    for name, *rules in _RULES:
        reasons, outcomes = [], []
        inputs, at = data, cutoff
        if name in _OPENING or name == "尾盘确认":
            inputs = opening if name in _OPENING else late
            if inputs:
                frame = frames["matched" if name in _OPENING else "trade"]
                at = frame["at"]
                reasons.append(f"仅按当时收件回看，行情 {frame['source'].astimezone(CHINA).time()}，"
                               f"核对 {at.astimezone(CHINA).time()}")
            else:
                reasons.append("缺当时有效的开盘撮合" if name in _OPENING else "缺尾盘连续成交及其当时区间")
        for rule in rules:
            field = rule.split()[0]
            if field not in inputs:
                passed, detail = None, "缺少证据"
            elif at is not None and at - inputs[field][1] > _maximum_age(name, field):
                passed, detail = None, "证据已过期"
            else:
                value = inputs[field][0]
                passed = _check(rule, value)
                with localcontext(Context(prec=9)):
                    shown = Decimal(value.numerator) / value.denominator if isinstance(value, Fraction) else value
                    detail = ("是" if value else "否") if type(value) is bool else str(shown)
                if field in comparisons:
                    detail += "，相对上证综指" if field.startswith("relative_return_") else "，按订单大小估算"
                if field == "sector_breadth_pct" and industry_counts is not None:
                    up, size = industry_counts
                    detail += f"%，当日行业上涨 {up}/{size} 只"
                if field == "seal_turnover_ratio" and closing_board is not None:
                    detail += "，收盘封单金额除以竞价成交额"
                detail += "，" + ("满足" if passed else "未满足")
            outcomes.append(passed)
            reasons.append(f"{_explain(rule)}（{detail}）")
        results.append(dict(group="研究", name=name, hit=None if None in outcomes else all(outcomes),
                            reasons=reasons))
    return results


def current_observations(bars, day, *, shanghai=None, turnover=None):
    """Observed unadjusted series only. No timestamps or outside scores inferred."""
    technical = _technical(bars)
    playbooks = _playbooks({}, bars, technical, [], day, None)
    technical.update(_prior_setup(bars))
    if turnover is not None:
        technical["turnover_pct"] = turnover
    comparisons = {}
    if shanghai:
        # Keep an index gap local to the affected horizon. No forward fill.
        history = [item for item in shanghai if item[0] <= day]
        for n in (61, 21):
            window = history[-n:]
            if len(window) == n and [v[0] for v in window] == [b["trade_date"] for b in bars[-n:]]:
                comparisons = _market_comparisons(bars, None, window)
                break
        technical.update(comparisons)
    inputs = {k: (v, None) for k, v in technical.items()}
    rules = _evaluate_rules(inputs, None, {}, {}, None, comparisons, None, None)
    return rules, playbooks


def missing_extensions():
    return [name for name, weight in _EXTENDED.values()]
