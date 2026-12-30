"""Eligibility for one verified daily snapshot. No fetching, signals or dispatch."""

import re
import unicodedata
from dataclasses import dataclass
from datetime import date
from decimal import Context, Decimal, localcontext
from fractions import Fraction
from typing import Literal


@dataclass(frozen=True)
class SnapshotKey:
    entity_id: str
    trade_date: date
    batch_id: str
    snapshot_id: str


@dataclass(frozen=True)
class DailyFacts:
    key: SnapshotKey
    quality: str
    trade_status: str
    is_st: bool | None
    tradable: bool | None
    turnover_pct: Decimal | int | None
    amount: Decimal | int | None
    amount_unit: str | None
    risk_score: Decimal | int | None
    name: str | None = None


Risk = Literal["clear", "unknown", "block"]

# These are decision outputs, never affirmative evidence for a later review.
RISK_REASONS = {
    scope: {"block": scope + "硬风险", "unknown": scope + "风险证据不足"}
    for scope in ("市场", "板块", "公告")
}


@dataclass(frozen=True)
class RiskReview:
    key: SnapshotKey
    market: Risk
    sector: Risk
    announcement: Risk


@dataclass(frozen=True)
class Contribution:
    name: str
    hit: bool
    adjusted: Decimal | int


@dataclass(frozen=True)
class Ensemble:
    key: SnapshotKey
    version: str
    components: tuple[Contribution, ...]


@dataclass(frozen=True)
class Decision:
    key: SnapshotKey
    status: Literal["blocked", "observe", "no_match", "eligible"]
    reasons: tuple[str, ...]


# Relative weights of the reviewed five-member ensemble, in twentieths.
# The denominator includes non-matches. Never renormalize a surviving subset.
_WEIGHTS = {"trend": 25, "momentum": 22, "breakout": 24, "quality": 18, "reversal": 15}


def _valid_key(key: SnapshotKey) -> bool:
    return (
        isinstance(key, SnapshotKey)
        and type(key.trade_date) is date
        and isinstance(key.entity_id, str)
        and re.fullmatch(r"(?:SH|SZ|BJ):stock:[0-9]{6}", key.entity_id) is not None
        and all(isinstance(s, str) and s and s.strip() == s and s.isprintable()
                for s in (key.batch_id, key.snapshot_id))
    )


def _number(value: object) -> bool:
    return type(value) is int or (type(value) is Decimal and value.is_finite())


def valid_score(value: object) -> bool:
    # Bound the size of denominators before converting decimals to exact ratios.
    return (_number(value) and 0 <= value <= 100
            and (type(value) is int or abs(value.as_tuple().exponent) <= 256))


def _complete(parts: tuple[Contribution, ...]) -> bool:
    if not isinstance(parts, tuple) or len(parts) != len(_WEIGHTS):
        return False
    if not all(isinstance(p, Contribution) and isinstance(p.name, str)
               and type(p.hit) is bool and valid_score(p.adjusted) for p in parts):
        return False
    return {p.name for p in parts} == _WEIGHTS.keys()


def warning_name(entity_id: str, name: str | None) -> bool:
    """Dated stock names can contradict a negative ST flag."""
    label = unicodedata.normalize("NFKC", name) if isinstance(name, str) else ""
    label = "".join(label.split()).upper()
    warning = re.match(r"(?:XD|XR|DR)?(?:S\*?ST|\*+ST|ST)", label)
    return bool(warning or "退市" in label or (entity_id.startswith("SZ:") and label.endswith("退")))


def risk_reasons(facts: DailyFacts, review: RiskReview | None) -> tuple[list[str], list[str]]:
    """Shared stock and coverage gates, independent of which rule produced the hit."""
    key = facts.key
    hard, missing = [], []
    if facts.quality != "available":
        missing.append("行情不可用或存在冲突")
    if facts.trade_status == "suspended":
        hard.append("停牌")
    elif facts.trade_status != "traded":
        missing.append("当日成交状态未确认")
    if warning_name(key.entity_id, facts.name):
        hard.append("证券简称含风险警示或退市标记")
    elif facts.is_st is True:
        hard.append("风险警示证券")
    elif facts.is_st is not False:
        missing.append("风险警示状态未知")
    if facts.tradable is False:
        hard.append("不可交易")
    elif facts.tradable is not True:
        missing.append("交易资格未知")

    if not _number(facts.turnover_pct) or facts.turnover_pct < 0:
        missing.append("换手率缺失或无效")
    if facts.amount_unit != "CNY" or not _number(facts.amount) or facts.amount < 0:
        missing.append("成交额或人民币单位未核实")
    elif facts.amount < 5_000_000:
        hard.append("成交额不足500万元")
    if not valid_score(facts.risk_score):
        missing.append("个股风险分缺失或无效")
    elif facts.risk_score >= 85:
        hard.append("个股风险分达到85")

    if not isinstance(review, RiskReview) or review.key != key:
        missing.append("风险证据缺失或快照不符")
    else:
        for name, state in (("市场", review.market), ("板块", review.sector),
                            ("公告", review.announcement)):
            if state == "block":
                hard.append(RISK_REASONS[name]["block"])
            elif state != "clear":
                missing.append(RISK_REASONS[name]["unknown"])

    return hard, missing


def assess_daily(facts: DailyFacts, review: RiskReview | None,
                 ensemble: Ensemble | None) -> Decision:
    """Check a validated quote and same-snapshot evidence before signal creation."""
    key = facts.key
    if not _valid_key(key):
        return Decision(key, "observe", ("证券身份、交易日或快照标识无效",))
    hard, missing = risk_reasons(facts, review)
    if not isinstance(ensemble, Ensemble) or ensemble.key != key:
        missing.append("组合证据缺失或快照不符")
    elif ensemble.version != "1.0.0" or not _complete(ensemble.components):
        missing.append("组合版本、成员或得分无效")

    if hard:
        return Decision(key, "blocked", tuple(hard + missing))
    if missing:
        return Decision(key, "observe", tuple(missing))

    # Compare before display rounding. No independent single-strategy pass flag
    # or externally supplied summary score can override the full calculation.
    parts = ensemble.components
    if not any(p.hit for p in parts):
        return Decision(key, "no_match", ("组合内没有策略命中",))
    # All threshold arithmetic is exact. Decimal precision affects display only.
    weighted = sum(_WEIGHTS[p.name] * Fraction(p.adjusted) for p in parts)
    net = weighted / sum(_WEIGHTS.values()) - Fraction(22, 100) * Fraction(facts.risk_score)
    with localcontext(Context(prec=34)):
        display = f"{max(0, Decimal(net.numerator) / net.denominator):.2f}"
    if net < 45:
        score = "未舍入组合分" if display == "45.00" else f"组合分 {display}"
        return Decision(key, "no_match", (f"扣除风险后{score}，低于 45 分门槛",))
    return Decision(key, "eligible", (f"扣除风险后组合分 {display}，达到 45 分门槛，风险审核通过",))
