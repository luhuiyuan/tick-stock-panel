# SPDX-FileCopyrightText: 2025-2026 Open Byte Inc. and QuantDinger contributors
# SPDX-License-Identifier: Apache-2.0
"""QD factor_benchmark.py Student t and BY, adapted from 0b88f90c.

The TSP caller rejects insufficient/degenerate samples before Student t.
"""
import math
from collections.abc import Sequence


def student_p(average: float, deviation: float, count: int) -> float:
    statistic = average / (deviation / math.sqrt(count))
    df = count - 1
    return _regularized_incomplete_beta(df / (df + statistic * statistic), df / 2.0, 0.5)


def _benjamini_hochberg(p_values: Sequence[float]) -> list[float]:
    count = len(p_values)
    if not count:
        return []
    ordered = sorted(range(count), key=lambda index: float(p_values[index]))
    adjusted = [1.0] * count
    running = 1.0
    for reverse_rank in range(count - 1, -1, -1):
        index = ordered[reverse_rank]
        rank = reverse_rank + 1
        candidate = min(1.0, float(p_values[index]) * count / rank)
        running = min(running, candidate)
        adjusted[index] = running
    return adjusted

def benjamini_yekutieli(p_values: Sequence[float]) -> list[float]:
    count = len(p_values)
    if not count:
        return []
    dependency_factor = sum(1.0 / index for index in range(1, count + 1))
    adjusted = _benjamini_hochberg(p_values)
    return [min(1.0, value * dependency_factor) for value in adjusted]

def _regularized_incomplete_beta(x: float, a: float, b: float) -> float:
    if x <= 0.0:
        return 0.0
    if x >= 1.0:
        return 1.0
    front = math.exp(
        math.lgamma(a + b)
        - math.lgamma(a)
        - math.lgamma(b)
        + a * math.log(x)
        + b * math.log1p(-x)
    )
    if x < (a + 1.0) / (a + b + 2.0):
        value = front * _beta_continued_fraction(a, b, x) / a
    else:
        value = 1.0 - (
            front
            * _beta_continued_fraction(b, a, 1.0 - x)
            / b
        )
    if not math.isfinite(value):
        return math.nan
    return min(1.0, max(0.0, value))

def _beta_continued_fraction(a: float, b: float, x: float) -> float:
    maximum_iterations = 200
    epsilon = 3.0e-14
    minimum = 1.0e-300
    qab = a + b
    qap = a + 1.0
    qam = a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < minimum:
        d = minimum
    d = 1.0 / d
    result = d
    for iteration in range(1, maximum_iterations + 1):
        even = 2 * iteration
        coefficient = iteration * (b - iteration) * x / (
            (qam + even) * (a + even)
        )
        d = 1.0 + coefficient * d
        if abs(d) < minimum:
            d = minimum
        c = 1.0 + coefficient / c
        if abs(c) < minimum:
            c = minimum
        d = 1.0 / d
        result *= d * c
        coefficient = -(a + iteration) * (qab + iteration) * x / (
            (a + even) * (qap + even)
        )
        d = 1.0 + coefficient * d
        if abs(d) < minimum:
            d = minimum
        c = 1.0 + coefficient / c
        if abs(c) < minimum:
            c = minimum
        d = 1.0 / d
        delta = d * c
        result *= delta
        if abs(delta - 1.0) <= epsilon:
            return result
    return math.nan
