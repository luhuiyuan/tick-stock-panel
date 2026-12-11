# SPDX-FileCopyrightText: 2025-2026 Open Byte Inc. and QuantDinger contributors
# SPDX-License-Identifier: Apache-2.0
"""QD numeric range rules, extracted from strategy_evolution/parameter_space.py.

Source: QuantDinger 0b88f90cd082d4c2a0a64ff3a56cfe7ae13e52b1.
Modified for TSP: only numeric rules are retained; four entry points are public.
License: LICENSES/Apache-2.0.txt at the repository root.
"""
import math
import re

_RISK_NAME_TOKENS = (
    "allocation",
    "budget",
    "exposure",
    "leverage",
    "position",
    "risk",
    "size",
    "stop",
    "take_profit",
    "target_pct",
    "weight",
)


def infer_numeric_range(name: str, kind: str, default: float | None) -> tuple[float, float, float]:
    value = float(default or 0.0)
    lowered = name.lower()
    if kind in {"int", "integer"} or re.search(r"period|lookback|window|length|bars|count|orders|layers|levels", lowered):
        base = max(2, round(value or 10))
        return max(1, base // 2), min(1000, max(base + 1, base * 2)), 1
    if is_percent_name(lowered):
        if value <= 0:
            return 0.0, 0.10, 0.01
        return _rounded(max(0.0, value * 0.5)), _rounded(min(1.0, max(value * 1.5, value + 0.01))), decimal_step(0.0, value)
    if value == 0:
        return -1.0, 1.0, 0.1
    low, high = sorted((value * 0.5, value * 1.5))
    return _rounded(low), _rounded(high), decimal_step(low, high)


def _parameter_role(name: str) -> str:
    lowered = name.lower()
    return "risk" if any(token in lowered for token in _RISK_NAME_TOKENS) else "signal"


def recommended_numeric_range(
    minimum: float,
    maximum: float,
    step: float,
    default: float | None,
    kind: str,
    name: str,
) -> tuple[float | int, float | int]:
    if default is None or not minimum <= default <= maximum:
        return minimum, maximum
    lowered = name.lower()
    period_like = bool(re.search(r"period|lookback|window|length|bars", lowered))
    if kind == "integer" and period_like:
        low_target, high_target = default * 0.5, default * 2.5
    elif kind == "percent" or _parameter_role(name) == "risk":
        low_target, high_target = default * 0.65, default * 1.15
    elif default == 0:
        span = max(step * 10, (maximum - minimum) * 0.25)
        low_target, high_target = -span, span
    else:
        low_target, high_target = default * 0.5, default * 1.5
    low = _snap_to_step(max(minimum, low_target), minimum, step, ceiling=False)
    high = _snap_to_step(min(maximum, high_target), minimum, step, ceiling=True)
    low, high = max(minimum, low), min(maximum, high)
    if high <= low:
        low, high = minimum, maximum
    if kind == "integer":
        return round(low), round(high)
    return _rounded(low), _rounded(high)


def _snap_to_step(value: float, minimum: float, step: float, *, ceiling: bool) -> float:
    units = (value - minimum) / step
    snapped_units = math.ceil(units) if ceiling else math.floor(units)
    return minimum + snapped_units * step


def is_percent_name(name: str) -> bool:
    lowered = name.lower()
    return any(token in lowered for token in ("pct", "percent", "ratio", "weight", "allocation", "fraction", "rate"))


def decimal_step(low: float, high: float) -> float:
    span = abs(float(high) - float(low))
    if span <= 0.02:
        return 0.001
    if span <= 0.2:
        return 0.005
    if span <= 2:
        return 0.05
    return 0.1


def _rounded(value: float) -> float:
    return round(float(value), 8)
