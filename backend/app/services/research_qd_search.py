# SPDX-FileCopyrightText: 2025-2026 Open Byte Inc. and QuantDinger contributors
# SPDX-License-Identifier: Apache-2.0
"""Adapted from QD 0b88f90c strategy_evolution/search.py (see LICENSES/Apache-2.0.txt).

Use indexes of the exact TSP discrete domain; never snap to an off-grid endpoint.
"""
from dataclasses import dataclass
from fractions import Fraction
from math import exp, log, prod, sqrt
from random import Random


@dataclass(frozen=True)
class Axis:
    name: str
    row: dict

    def size(self) -> int:
        if 'options' in self.row:
            return len(self.row['options'])
        low, high, step = (Fraction(str(self.row[k])) for k in ('min', 'max', 'step'))
        return (high - low) // step + 1

    def value(self, idx):
        if 'options' in self.row:
            return self.row['options'][idx]
        value = Fraction(str(self.row['min'])) + idx * Fraction(str(self.row['step']))
        return int(value) if self.row['type'] == 'int' else float(value)

    @property
    def categorical(self):
        return 'options' in self.row


class ResearchSampler:
    def __init__(self, domain, names, seed):
        self.axes = [Axis(name, domain['parameters'][name]) for name in names]
        self.sizes = tuple(axis.size() for axis in self.axes)
        self.space = prod(self.sizes)
        self.random = Random(seed)

    def candidate(self, indexes):
        return {axis.name: axis.value(idx) for axis, idx in zip(self.axes, indexes, strict=True)}

    def _combination_at(self, index):
        values = []
        for size in reversed(self.sizes):
            index, offset = divmod(index, size)
            values.append(offset)
        return tuple(reversed(values))

    @staticmethod
    def _spread(size, count):
        return tuple(round(Fraction(i * (size - 1), max(1, count - 1))) for i in range(count))

    def grid(self, target, attempts):
        # QD grid chooses evenly spaced primary indices, then bounded backups.
        primary = self._spread(self.space, min(target, self.space))
        seen = set(primary)
        for flat in (*primary, *(i for i in self._spread(self.space, min(attempts, self.space)) if i not in seen)):
            yield self._combination_at(flat)

    def stratified(self, target, attempts):
        # QD stratified random: per-axis shuffled strata followed by random top-up.
        if self.space <= target:
            indices = list(range(self.space))
            self.random.shuffle(indices)
            yield from map(self._combination_at, indices)
        else:
            columns = []
            for size in self.sizes:
                strata = list(range(target))
                self.random.shuffle(strata)
                columns.append([min(size - 1, int((slot + self.random.random()) * size / target)) for slot in strata])
            yield from zip(*columns, strict=True)
        for _ in range(attempts):
            yield self.uniform()
        # For a small finite domain, ensure random duplicates cannot hide eligible points.
        if self.space <= attempts:
            yield from self.grid(target, attempts)

    def uniform(self):
        return tuple(self.random.randrange(size) for size in self.sizes)

    def tpe(self, history, seen):
        if len(history) < max(5, len(self.axes) + 1):
            return self.uniform()
        ranked = sorted(history, key=lambda row: row[1], reverse=True)
        split = max(3, int(len(ranked) * 0.25))
        good = [row[0] for row in ranked[:split]]
        bad = [row[0] for row in ranked[split:]]
        best, best_ratio = None, -float('inf')
        for _ in range(48):
            proposal = tuple(self._tpe_value(i, good) for i in range(len(self.axes)))
            if proposal in seen:
                continue
            ratio = sum(self._density_ratio(i, value, good, bad) for i, value in enumerate(proposal))
            if ratio > best_ratio:
                best, best_ratio = proposal, ratio
        return self.uniform() if best is None else best

    def _tpe_value(self, i, good):
        values = [row[i] for row in good]
        size = self.sizes[i]
        if self.axes[i].categorical:
            distinct = list(dict.fromkeys(values))
            return self.random.choices(distinct, weights=[values.count(v) + 1 for v in distinct])[0]
        center = self.random.choice(values)
        bandwidth = max((size - 1) / max(6.0, sqrt(len(values)) * 3), 1.0)
        for _ in range(8):
            value = self.random.gauss(center, bandwidth)
            if 0 <= value <= size - 1:
                return round(value)
        return self.random.randrange(size)

    def _density_ratio(self, i, value, good, bad):
        def density(rows):
            if self.axes[i].categorical:
                return (sum(row[i] == value for row in rows) + 1) / (len(rows) + 2)
            width = max((self.sizes[i] - 1) / 12, 1.0)
            return sum(exp(-0.5 * ((value - row[i]) / width) ** 2) for row in rows) / (len(rows) * width) + 1e-12
        return log(density(good)) - log(density(bad))
