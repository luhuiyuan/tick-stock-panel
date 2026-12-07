"""Find and vary explicit thresholds without changing the registered signal."""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass
from datetime import date
from itertools import combinations, islice, pairwise

import polars as pl

from app.backtest.signal_assessment import SignalAssessmentRules, assess_signal
from app.strategy import custom_signals

# Conservative allow-list: status, counts, prices used by limit guards, and
# unknown factor units (including user-defined fields) are not auto-tuned.
_CONTINUOUS = frozenset({
    "change_pct", "amplitude", "turnover_rate", "vol_ratio_5d", "annual_vol_20d",
    "rsi_6", "rsi_14", "rsi_24", "kdj_k", "kdj_d", "kdj_j", "macd_dif", "macd_dea", "macd_hist",
    "momentum_5d", "momentum_10d", "momentum_20d", "momentum_30d", "momentum_60d",
})


@dataclass(frozen=True)
class Threshold:
    index: int
    field: str
    operator: str
    original: float
    offset: int


def identify_thresholds(signal: dict) -> tuple[Threshold, ...]:
    if (custom_signals.signal_type(signal) != custom_signals.TYPE_ATOM
            or signal.get("timeframe", custom_signals.TIMEFRAME_DAILY) != custom_signals.TIMEFRAME_DAILY):
        return ()
    custom_signals.validate(signal)
    result = []
    for i, condition in enumerate(signal["conditions"]):
        field, op, raw = (condition[k] for k in ("left", "op", "right"))
        if field not in _CONTINUOUS or op not in {"<", "<=", ">", ">="} or isinstance(raw, bool):
            continue
        try:
            value = float(raw)
        except (TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(value) and value != 0:
            result.append(Threshold(i, field, op, value, int(condition.get("leftDays", 0))))
    return tuple(result)


def coarse_points(threshold: Threshold, eligible_training_operand: pl.Series) -> tuple[float, ...]:
    """The caller supplies the original LHS, with its original lag applied."""
    values = eligible_training_operand.cast(pl.Float64).drop_nulls()
    values = values.filter(values.is_finite())
    if values.n_unique() < 2:
        return (threshold.original,)
    return tuple(sorted({threshold.original, *(values.quantile(q, interpolation="linear")
                                              for q in (.10, .25, .50, .75, .90))}))


def refine_points(coarse_training_scores: Mapping[float, float | None], minimum: float) -> tuple[float, ...]:
    """Refine only adjacent points meeting the same frozen training criterion."""
    points = sorted(coarse_training_scores)
    midpoints = set()
    for lo, hi in pairwise(points):
        scores = (coarse_training_scores[lo], coarse_training_scores[hi])
        if all(s is not None and math.isfinite(s) and s >= minimum for s in scores):
            midpoint = lo / 2 + hi / 2
            if lo < midpoint < hi:
                midpoints.add(midpoint)
    return tuple(sorted(midpoints))


def with_thresholds(signal: dict, replacements: Mapping[int, float]) -> dict:
    allowed = {threshold.index for threshold in identify_thresholds(signal)}
    if not replacements or not set(replacements) <= allowed:
        raise ValueError("只能替换已识别的数值门槛")
    if any(isinstance(value, bool) or not math.isfinite(value) for value in replacements.values()):
        raise ValueError("扫参值必须为有限数值")
    variant = deepcopy(signal)
    for index, value in replacements.items():
        variant["conditions"][index]["right"] = value
    custom_signals.validate(variant)
    return variant


@dataclass(frozen=True)
class ScanRules:
    max_thresholds: int
    max_pairs: int
    max_review: int

    def __post_init__(self):
        if not (1 <= self.max_thresholds <= 8 and 0 <= self.max_pairs <= 8 and 1 <= self.max_review <= 12):
            raise ValueError("扫参范围超过首版单项上限")


def scan_thresholds(
    signal: dict, facts: pl.DataFrame, calendar: Sequence[date], *, train_start: date,
    validation_segments: Sequence[tuple[date, date]], rules: SignalAssessmentRules,
    limits: ScanRules, initial_direction: int,
) -> dict:
    """Search training facts, freeze a bounded shortlist, then independently review it once."""
    thresholds = identify_thresholds(signal)[:limits.max_thresholds]
    if not thresholds:
        return {"status": "not_applicable", "trials": 0, "variants": []}
    if initial_direction not in (-1, 1) or not validation_segments or "eligible" not in facts.columns:
        raise ValueError("扫参缺少初检方向、历史资格或独立复核窗口")
    facts = facts.sort("symbol", "date")
    training = facts.filter(pl.col("date") < validation_segments[0][0])
    tests: dict[tuple[tuple[int, float], ...], dict] = {}

    def evaluate(panel, replacements, training_only):
        variant = with_thresholds(signal, dict(replacements)) if replacements else signal
        expr = custom_signals.build_expressions([variant]).get(custom_signals.resolve_column(variant))
        if expr is None or not set(expr.meta.root_names()) <= set(panel.columns):
            raise ValueError("扫参输入缺少原信号所需字段")
        return assess_signal(panel.with_columns(expr.alias("signal")), calendar, train_start=train_start,
                             validation_segments=validation_segments, rules=rules, training_only=training_only)

    def measure(changes):
        if changes not in tests:
            tests[changes] = evaluate(training, changes, True)
        result = tests[changes]
        return abs(result["train"]["excess"]) if result["status"] == "scored" else None

    def supported(value):
        return value is not None and value > rules.min_excess

    choices = {}
    singles = set()
    for threshold in thresholds:
        index = threshold.index
        operand = pl.col(threshold.field).shift(threshold.offset).over("symbol")
        values = training.with_columns(operand.alias("_operand")).filter(
            (pl.col("date") >= train_start) & pl.col("eligible"),
        )["_operand"]
        points = coarse_points(threshold, values)
        def key(value, original=threshold.original, index=index):
            return () if value == original else ((index, value),)
        scores = {value: measure(key(value)) for value in points}
        direction = {value: tests[key(value)]["direction"] for value in points}
        stable = set()
        for lo, hi in pairwise(points):
            if supported(scores[lo]) and supported(scores[hi]) and direction[lo] == direction[hi]:
                stable.update((lo, hi))
                for mid in refine_points({lo: scores[lo], hi: scores[hi]}, rules.min_excess):
                    candidate = key(mid)
                    if supported(measure(candidate)) and tests[candidate]["direction"] == direction[lo]:
                        stable.add(mid)
        valid = [key(value) for value in stable if key(value)]
        if valid:
            singles.update(valid)
            choices[index] = min(valid, key=lambda item: (-measure(item), item))[0]

    shortlist = set(singles)
    pairs = combinations(sorted(choices.values()), 2)
    for pair in islice(pairs, limits.max_pairs):
        if supported(measure(pair)):
            shortlist.add(pair)
    locked = tuple(sorted(shortlist, key=lambda item: (-measure(item), item))[:limits.max_review])
    reviewed = []
    for changes in locked:
        result = evaluate(facts, changes, False)
        reviewed.append({"thresholds": dict(changes), "assessment": result,
                         "reversed": result["status"] == "passed" and result["direction"] != initial_direction})
    return {"status": "completed", "trials": len(tests), "variants": reviewed}
