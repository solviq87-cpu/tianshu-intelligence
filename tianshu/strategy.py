"""Daily rule evidence and individual contributions for the 1.0.0 ensemble."""

from decimal import Context, Decimal, ROUND_HALF_UP, localcontext
from fractions import Fraction

from contracts.daily_eligibility import Contribution, Ensemble, SnapshotKey, valid_score


# Raw points for a satisfied condition. Only the individual risk limit is a maximum.
_RULES = {
    "trend": ("趋势", 55, (
        ("trendScore", "短中期趋势", 60, 25),
        ("relativeStrengthScore", "相对强度", 60, 25),
        ("maAlignmentScore", "均线结构", 55, 20),
    )),
    "momentum": ("动量", 50, (
        ("momentumScore", "动量强度", 60, 30),
        ("closeStrengthScore", "收盘强度", 55, 20),
        ("turnoverQualityScore", "换手质量", 50, 15),
    )),
    "breakout": ("突破", 55, (
        ("breakoutScore", "有效突破", 65, 30),
        ("volumeScore", "量能确认", 55, 20),
        ("positionScore", "位置安全", 50, 15),
    )),
    "quality": ("质量", 50, (
        ("fundFlowScore", "资金强度", 55, 25),
        ("liquidityScore", "流动性", 50, 15),
        ("riskScore", "个股风险", 45, 20),
    )),
    "reversal": ("反转", 45, (
        ("oversoldScore", "超跌修复", 60, 25),
        ("reversalScore", "反转确认", 55, 25),
    )),
}
_MARKET_FIELDS = {
    "breadthScore": "市场宽度", "indexTrendScore": "指数趋势",
    "marketVolumeScore": "市场量能", "riskScore": "市场风险分",
    "volatilityScore": "波动率", "sentimentScore": "市场情绪",
}


def _finite(value):
    return type(value) is int or (type(value) is Decimal and value.is_finite())


def _valid_change(value):
    if type(value) is Fraction:
        return True
    return _finite(value) and (type(value) is int or abs(value.as_tuple().exponent) <= 256)


def _display(value):
    if type(value) is Fraction:
        return str(Decimal(value.numerator) / value.denominator)
    return str(value)


def observed_breadth(*, universe_size, qualified_observed, qualified_up, qualified_down, qualified_flat):
    """Use only the qualified daily partition, never the screened securities."""
    counts = universe_size, qualified_observed, qualified_up, qualified_down, qualified_flat
    if (not all(type(n) is int and 0 <= n < 2**53 for n in counts)
            or universe_size == 0 or qualified_observed > universe_size
            or qualified_up + qualified_down + qualified_flat != qualified_observed):
        raise ValueError("全市场分母、合格覆盖与涨跌平家数不符")
    if 5 * qualified_observed < 4 * universe_size:
        return None
    # This one source rule publishes the binary64 ratio with JS toFixed(2).
    # Coverage is tested on counts before rounding. Downstream math stays exact.
    ratio = float(100 * qualified_up) / qualified_observed
    return Decimal.from_float(ratio).quantize(Decimal("0.01"), context=Context(prec=34, rounding=ROUND_HALF_UP))


def observed_volume_ratio(bars, *, research=False):
    """Today's shares / prior five sessions' mean on a validated daily window.

    Same identity, session continuity and finality are checked when assembling
    the bars. Only the old research indicator publishes a binary64 ratio.
    """
    if len(bars) < 6:
        return None
    volumes = [bar.get("volume") for bar in bars[-6:]]
    if any(value is None for value in volumes):
        return None
    if any(not _valid_change(value) or not 0 <= value < 2**53 or value != int(value)
           for value in volumes):
        raise ValueError("量比窗口须为逐日实际成交股数")
    total = sum(map(int, volumes[:-1]))
    if not total:
        return None
    if research:
        # historical-indicators.js rounds the mean to binary64 before division.
        return int(volumes[-1]) / (total / 5)
    return Fraction(5 * int(volumes[-1]), total)


def market_regime(market):
    """One decision for scoring and review. Multipliers are percentages."""
    if isinstance(market, dict) and market.keys() - set(_MARKET_FIELDS):
        raise ValueError("市场分项中存在未知或重复口径的字段")
    missing = [label for field, label in _MARKET_FIELDS.items()
               if not isinstance(market, dict) or not valid_score(market.get(field))]
    if missing:
        return dict(regime=None, attack=None, defense=None, missing=missing, multipliers=None)
    breadth, trend, volume, risk, volatility, sentiment = (Fraction(market[k]) for k in _MARKET_FIELDS)
    attack = 28 * (breadth + trend) + 16 * (volume + sentiment) - 12 * risk
    defense = 45 * risk + 30 * volatility + 25 * (100 - breadth)
    weights = dict.fromkeys(_RULES, 100)
    weights["quality"] = 115
    if attack >= 6600 and defense < 4800:
        regime = "进攻"
        weights.update(trend=120, momentum=120, breakout=130, quality=90)
    elif defense >= 6000:
        regime = "防守"
        weights.update(trend=65, momentum=55, breakout=45)
    elif trend >= 60 and breadth >= 52:
        regime = "趋势"
        weights["reversal"] = 75
    elif volatility >= 65 and trend < 50:
        regime = "均值回归"
        weights["reversal"] = 130
    else:
        regime = "中性"

    def display(value):
        # Both inputs are already in hundredths. Round only for display.
        n = min(10000, max(0, (value + Fraction(1, 2)) // 1))
        return f"{n // 100}.{n % 100:02d}"

    return dict(regime=regime, attack=display(attack), defense=display(defense),
                missing=[], multipliers=weights)


def _derive_scores(values, pct, turnover, amount_cny, volume_ratio):
    """Only fill absent scores with the reviewed rule and observed inputs."""
    origins = {}
    if _valid_change(pct):
        for field, slope in (("momentumScore", 6), ("closeStrengthScore", 5)):
            if field not in values:
                values[field] = min(100, max(0, 50 + slope * Fraction(pct)))
                origins[field] = f"（涨跌幅 {_display(pct)}% 折算）"
    if "turnoverQualityScore" not in values and _finite(turnover) and turnover >= 0:
        values["turnoverQualityScore"] = 70 if 2 <= turnover <= 20 else 45
        origins["turnoverQualityScore"] = f"（换手率 {turnover}% 折算）"
    if "liquidityScore" not in values and _finite(amount_cny) and amount_cny >= 0:
        if amount_cny >= 50_000_000:
            points = 80
        elif amount_cny >= 10_000_000:
            points = 60
        else:
            points = 30 if amount_cny else 0
        values["liquidityScore"] = points
        origins["liquidityScore"] = f"（成交额 {amount_cny} 元分档）"
    if volume_ratio is not None:
        if not (_valid_change(volume_ratio) and volume_ratio >= 0):
            raise ValueError("量比必须是口径明确的非负数值")
        measured = min(100, Fraction(volume_ratio) * 40)
        ratio = _display(volume_ratio)
        if "volumeScore" not in values:
            values["volumeScore"] = measured
            origins["volumeScore"] = f"（量比 {ratio} × 40，上限 100）"
        elif valid_score(values["volumeScore"]) and values["volumeScore"] == measured:
            origins["volumeScore"] = f"（与量比 {ratio} 折算一致）"
        # A different direct score may have its own basis. Never use it
        # to synthesize a missing breakout score.
        if ("breakoutScore" not in values and "volumeScore" in origins
                and valid_score(values.get("trendScore"))
                and valid_score(values.get("relativeStrengthScore"))):
            inputs = (values["trendScore"], values["relativeStrengthScore"], values["volumeScore"])
            values["breakoutScore"] = sum(map(Fraction, inputs)) / 3
            origins["breakoutScore"] = "（趋势、相对强度和量能的均值）"
    return origins


def evaluate(key: SnapshotKey, pct: Decimal | Fraction, turnover: Decimal | None,
             factors: dict, market: dict, *, amount_cny=None,
             volume_ratio=None, gaps: list[str] | None = None) -> tuple[Ensemble | None, list[dict]]:
    """Inputs use percentage points. Keep complete rule evidence on partial days."""
    return _assess(key, pct, turnover, factors, market_regime(market),
                   amount_cny=amount_cny, volume_ratio=volume_ratio, gaps=gaps)


def _assess(key, pct, turnover, factors, environment, *, amount_cny, volume_ratio, gaps, partial=None):
    """All securities in one batch share the same verified regime."""
    values = factors.copy() if isinstance(factors, dict) else {}
    if values.keys() - {name for _, _, rules in _RULES.values() for name, *_ in rules}:
        raise ValueError("因子中存在未知或重复口径的字段")
    multipliers = environment["multipliers"]
    if multipliers is None and gaps is not None:
        gaps.append("市场分项缺失或无效（" + "、".join(environment["missing"]) + "）")
    evidence = []
    contributions = []
    with localcontext(Context(prec=34, rounding=ROUND_HALF_UP)):
        origins = _derive_scores(values, pct, turnover, amount_cny, volume_ratio)
        for family, (name, threshold, rules) in _RULES.items():
            missing = {field: label for field, label, *_ in rules
                       if field not in origins and not valid_score(values.get(field))}
            score = 0
            reasons = []
            for field, label, limit, points in rules:
                maximum = field == "riskScore"
                op = "≤" if maximum else "≥"
                if field in missing:
                    state = "分值无效" if field in values else "缺证"
                    reasons.append(f"{label}{state}，要求 {op} {limit} 分")
                    continue
                value = values[field]
                satisfied = value <= limit if maximum else value >= limit
                if satisfied:
                    score += points
                display = _display(value)
                if value != limit and abs(Fraction(value) - limit) < Fraction(1, 10000):
                    display = ("略低于" if value < limit else "略高于") + str(limit)
                reason = f"{label} {display} 分{origins.get(field, '')}，要求 {op} {limit} 分"
                if missing:
                    reason += f"，达到（+{points}）" if satisfied else "，未达"
                reasons.append(reason)
            hit = score >= threshold
            if missing:
                # Keep observed conditions separate from complete rules. Even
                # a proven momentum threshold does not supply missing turnover.
                labels = [label for field, label in missing.items()
                          if field != "turnoverQualityScore" or field in values]
                independent = hit and not labels and family == "momentum" and turnover is None
                if partial is not None:
                    partial.append(dict(name=name, threshold=threshold, known=len(rules) - len(missing),
                                        total=len(rules), independent=independent, reasons=reasons))
                if gaps is not None and labels:
                    gaps.append(name + "因子缺失或无效（" + "、".join(labels) + "）")
                if gaps is not None and independent:
                    gaps.append(f"{name}独立命中，已核 {score} 分，门槛 {threshold} 分。"
                                + "。".join(reasons) + "，不计入组合")
                continue
            evidence.append(dict(name=name, hit=hit, score=score, threshold=threshold, reasons=reasons))
            if multipliers is not None:
                # Cap before the market adjustment, round only after applying it.
                scaled = Decimal(min(score, threshold)) * multipliers[family] / threshold
                adjusted = min(Decimal(100), scaled).quantize(Decimal("0.01"))
                contributions.append(Contribution(family, hit, adjusted))
    if (len(contributions) != len(_RULES) or not _valid_change(pct)
            or not _finite(turnover) or turnover < 0):
        return None, evidence
    return Ensemble(key, "1.0.0", tuple(contributions)), evidence


def research_components(bars, *, turnover=None):
    """Show only measurable original components, never construct an ensemble."""
    values = {}
    amount = bars[-1]["amount"] if bars else None
    ratio = observed_volume_ratio(bars) if len(bars) >= 6 and all(b["volume"] for b in bars[-6:]) else None
    origins = _derive_scores(values, None, turnover, amount, ratio)
    return [dict(name=name, observed=[label + " " + _display(values[key]) + origins[key]
                                      for key, label, *_ in terms if key in values],
                 missing=[label for key, label, *_ in terms if key not in values])
            for name, _, terms in _RULES.values()]
