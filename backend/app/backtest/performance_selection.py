"""Compare existing independent-execution reports without recomputing trades."""
from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from app.backtest.metrics_schema import CORE

FULL_REPORT_MODE = "full"
FULL_REPORT_KIND = "candidate_execution"


def is_full_candidate_report(stats: object) -> bool:
    """Shared full-report contract used by local/remote/initial-check guards."""
    return isinstance(stats, Mapping) and (
        stats.get("mode"), stats.get("full_kind"),
    ) == (FULL_REPORT_MODE, FULL_REPORT_KIND)


@dataclass(frozen=True)
class SelectionRules:
    min_trades: int
    min_exit_days: int
    min_mean: float
    min_median: float
    max_mean_drop: float
    max_win_rate_drop: float

    def __post_init__(self):
        if (min(self.min_trades, self.min_exit_days) < 1
                or not all(math.isfinite(v) for v in (self.min_mean, self.min_median,
                                                       self.max_mean_drop, self.max_win_rate_drop))
                or min(self.max_win_rate_drop, self.max_mean_drop) < 0):
            raise ValueError('研究筛选门槛无效')


def _metrics(report: Mapping) -> dict | None:
    stats = report.get('stats')
    if report.get('error') or not isinstance(stats, Mapping):
        return None
    if not is_full_candidate_report(stats):
        return None
    if not all(key in stats for key in CORE):
        return None
    out = {key: stats[key] for key in CORE}
    for key, value in out.items():
        if key == 'profit_factor' and value is None:
            continue  # Existing report uses null when there are no losses.
        if type(value) not in (int, float) or not math.isfinite(value):
            return None
    return out


def evaluate_candidate(report: Mapping, baselines: Sequence[Mapping], *, signal_count: int,
                       rules: SelectionRules) -> dict:
    """Caller binds A, B and A∧B to the same locked window, exits and costs."""
    if signal_count not in {1, 2} or len(baselines) != (2 if signal_count == 2 else 0):
        raise ValueError('双信号必须分别与两条单信号基线比较')
    metrics = _metrics(report)
    references = [_metrics(raw) for raw in baselines]
    if metrics is None or any(base is None for base in references):
        return {'status': 'insufficient_evidence', 'metrics': metrics, 'comparisons': []}
    checks = [
        ('n_trades', metrics['n_trades'], rules.min_trades), ('n_days', metrics['n_days'], rules.min_exit_days),
        ('avg_return', metrics['avg_return'], rules.min_mean),
        ('median_return', metrics['median_return'], rules.min_median),
    ]
    for index, base in enumerate(references, start=1):
        checks.extend((
            (f'baseline_{index}.avg_return', metrics['avg_return'], base['avg_return'] - rules.max_mean_drop),
            (f'baseline_{index}.win_rate', metrics['win_rate'], base['win_rate'] - rules.max_win_rate_drop),
        ))
    checks = [{'key': key, 'actual': actual, 'minimum': minimum, 'passed': actual >= minimum}
              for key, actual, minimum in checks]
    return {'status': 'passed' if all(check['passed'] for check in checks) else 'not_passed',
            'metrics': metrics, 'comparisons': checks}
