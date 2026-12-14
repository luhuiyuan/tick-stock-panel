# SPDX-FileCopyrightText: 2025-2026 Open Byte Inc. and QuantDinger contributors
# SPDX-License-Identifier: Apache-2.0
"""QD full-period objectives, adapted to evidence from the TSP Matrix account.

Source: 0b88f90c strategy_evolution/{engine,models,statistics}.py and
strategy_v2/{runtime,frequencies}.py. License: LICENSES/Apache-2.0.txt.
"""
from itertools import pairwise
from math import exp, isfinite, sqrt
from statistics import mean, pstdev

RULES_VERSION = 'qd-0b88f90c-tsp-account-full-v1'


EQUITY_RULES_VERSION = 'tsp-upstream-equity-full-v1'


def _sigmoid(x):
    return 1.0 / (1.0 + exp(-max(-30.0, min(30.0, x))))


def score_account(objective, equity, initial, activity, *, include_boundary_return=False, expected_dates=None):
    base = {
        'objective': objective, 'rules_version': RULES_VERSION, 'direction': 'maximize',
        'equity_basis': 'tsp_matrix_account_daily_net_equity',
        'window': {'start': activity['start'], 'end': activity['end']},
        'units': {'return_pct': 'percentage_points', 'max_drawdown_pct': 'percentage_points_negative',
                  'sharpe': 'annualized_ratio', 'win_rate_pct': 'percentage_points', 'activity': 'count',
                  'score': 'percentage_points' if objective == 'return' else 'qd_objective_points'},
        'inputs': None, 'score': None,
    }
    equity_only = expected_dates is not None and objective in ('return', 'drawdown')
    if equity_only:
        base['rules_version'] = EQUITY_RULES_VERSION
        base['equity_basis'] = 'upstream_account_daily_net_equity'
    if not equity_only and activity['coverage'] != 'complete':
        return {**base, 'unavailable_reason': 'ACCOUNT_ACTIVITY_UNVERIFIED'}
    if ([row['date'] for row in equity] != list(expected_dates if equity_only else activity['dates'])
            or not isinstance(initial, (int, float)) or not isfinite(initial) or initial <= 0):
        return {**base, 'unavailable_reason': 'ACCOUNT_EQUITY_UNVERIFIED'}
    values = [row.get('value') for row in equity]
    if len(values) < 2 or any(type(v) not in (float, int) or not isfinite(v) or v <= 0 for v in values):
        return {**base, 'unavailable_reason': 'ACCOUNT_EQUITY_UNVERIFIED'}
    sells = [] if equity_only else [event for event in activity['events'] if event['kind'] == 'sell']
    if any(type(event.get('pnl_amount')) not in (float, int) or not isfinite(event['pnl_amount']) for event in sells):
        return {**base, 'unavailable_reason': 'ACCOUNT_CLOSURE_UNVERIFIED'}
    ret = (values[-1] / initial - 1.0) * 100.0
    peak, drawdown = initial, 0.0
    for value in values:
        peak = max(peak, value)
        drawdown = min(drawdown, (value / peak - 1.0) * 100.0)
    # QD full-period reporting uses changes between observed points; initial
    # cash anchors return and drawdown but is not an extra Sharpe observation.
    observations = [initial, *values] if include_boundary_return else values
    returns = [current / previous - 1.0 for previous, current in pairwise(observations)]
    volatility = pstdev(returns)
    sharpe = mean(returns) / volatility * sqrt(252) if volatility > 0 else 0.0
    active = activity['activity']
    inputs = {'return_pct': ret, 'max_drawdown_pct': drawdown, 'sharpe': sharpe, 'periods_per_year': 252,
              'sharpe_std_ddof': 0, 'sample_count': len(values), 'activity': active,
              'closed_trades': activity['closed_trades'], 'successful_executions': activity['successful_executions'],
              'win_rate_pct': None if equity_only else 100.0 * sum(event['pnl_amount'] > 0 for event in sells) / len(sells) if sells else 0.0}
    if objective == 'return':
        score = ret
    elif objective == 'drawdown':
        score = -abs(drawdown) if ret > 0 else -1000 + ret
    else:
        weights = {'return': .25, 'sharpe': .3, 'drawdown': .2, 'stability': .15}
        base['weights'] = weights
        # QD training_score over one full period: stability is one; decay has no weight here.
        score = 100.0 * (.25 * _sigmoid(ret / 12.0) + .3 * _sigmoid(sharpe)
                         + .2 * max(0.0, 1.0 - min(abs(drawdown) / 50.0, 1.0)) + .15) / sum(weights.values())
        score = round(score * sqrt(min(1.0, active / 8.0)), 4)
    return {**base, 'inputs': inputs, 'score': score, 'unavailable_reason': None}
