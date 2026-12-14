# SPDX-FileCopyrightText: 2025-2026 Open Byte Inc. and QuantDinger contributors
# SPDX-License-Identifier: Apache-2.0
"""QD single split, validation selection and recommendation adapted to TSP daily evidence.

Source: 0b88f90c strategy_evolution/{walk_forward,engine,statistics}.py.
License: LICENSES/Apache-2.0.txt.
"""
from dataclasses import replace
from datetime import date
from fractions import Fraction
from math import ceil, sqrt

from app.backtest.evidence import json_digest
from app.services.backtest_job_store import BacktestJobError
from app.services.research_qd_objectives import _sigmoid, score_account

WINDOW_KEYS = {'evaluation_mode', 'train_ratio', 'blind_ratio', 'embargo_bars', 'top_candidates'}
MULTIPLIERS = (1.0, 1.5, 2.0, 3.0)
BALANCED_WEIGHTS = {'return': .25, 'sharpe': .30, 'drawdown': .20, 'stability': .15, 'decay': .10}


def evaluation_settings(request):
    mode = request.get('evaluation_mode', 'full')
    if mode not in ('full', 'segmented'):
        raise ValueError('未知研究评估模式')
    if mode == 'full':
        if (WINDOW_KEYS - {'evaluation_mode'}) & request.keys():
            raise ValueError('整段评估不能提交分窗参数')
        return {'mode': mode}
    train, blind = request.get('train_ratio', .55), request.get('blind_ratio', .2)
    gap, top = request.get('embargo_bars', 0), request.get('top_candidates', 5)
    if (type(train) not in (int, float) or not .4 <= train <= .65
            or type(blind) not in (int, float) or not 0 <= blind <= .3
            or type(gap) is not int or not 0 <= gap <= 30
            or type(top) is not int or not 1 <= top <= 10):
        raise ValueError('分窗比例、隔离根数或短名单设置超出允许范围')
    return {'mode': mode, 'train_ratio': train, 'blind_ratio': blind, 'embargo_bars': gap, 'top_candidates': top}


def _window(axis):
    return {'start': axis[0], 'end': axis[-1], 'bars': len(axis)}


def freeze_windows(settings, dates, warmup=0):
    if len(dates) < 2 or dates != sorted(set(dates)):
        raise ValueError('冻结观测日期不足或无序')
    full = _window(dates)
    plan = {**settings, 'axis': dates, 'full': full, 'development': full, 'train': None, 'validation': None,
            'blind': None, 'embargo_dates': [], 'stress': {'window': full, 'multipliers': list(MULTIPLIERS), 'reuse_1x': True}}
    if settings['mode'] == 'full':
        return plan
    gap, size = settings['embargo_bars'], len(dates)
    has_blind = settings['blind_ratio'] > 0
    minimum = max(40, min(120, warmup))
    min_blind = 20 if has_blind else 0
    if size < minimum + 30 + min_blind + gap * (2 if has_blind else 1):
        raise ValueError('冻结观测不足以支持训练、验证、隔离及留出计划')
    blind_bars = min(max(20, int(size * Fraction(str(settings['blind_ratio'])))), size - minimum - 30 - 2 * gap) if has_blind else 0
    dev_end = size - blind_bars - (gap if has_blind else 0)
    train_end = min(dev_end - gap - 30, max(minimum, int(size * Fraction(str(settings['train_ratio'])))))
    plan.update(minimum_train_bars=minimum, train=_window(dates[:train_end]), validation=_window(dates[train_end+gap:dev_end]),
                development=_window(dates[:dev_end]), embargo_dates=dates[train_end:train_end+gap],
                blind_embargo_dates=dates[dev_end:size-blind_bars] if has_blind else [])
    if has_blind:
        plan['blind'] = _window(dates[-blind_bars:])
        plan['stress']['window'] = plan['blind']
    else:
        # Full requested interval equals development (with the same configured embargo).
        assert plan['full'] == plan['development']
    return plan


def window_score(row, window, objective, *, sliced=False):
    start, end = window['start'], window['end']
    curve = row.get('research_cash_curve', row['equity_curve'])
    initial = row['config']['initial_capital']
    prior = [point['value'] for point in curve if point['date'] < start]
    equity = [point for point in curve if start <= point['date'] <= end]
    activity = row['account_activity']
    opening_positions = None
    if activity['coverage'] == 'complete':
        opening = set()
        for event in activity['events']:
            if event['date'] >= start:
                continue
            if event['kind'] == 'buy':
                opening.add(event['symbol'])
            elif event['kind'] in ('sell', 'terminal_settlement'):
                opening.discard(event['symbol'])
        opening_positions = sorted(opening)
        events = [e for e in activity['events'] if start <= e['date'] <= end]
        executions = sum(e['kind'] in ('buy', 'sell') for e in events)
        closed = sum(e['kind'] == 'sell' for e in events)
        activity = {**activity, 'start': start, 'end': end,
                    'dates': [d for d in activity['dates'] if start <= d <= end], 'events': events,
                    'successful_executions': executions, 'closed_trades': closed, 'activity': max(executions, closed),
                    'terminal_settlements': sum(e['kind'] == 'terminal_settlement' for e in events),
                    'open_positions': sum(e['kind'] == 'open_position' for e in events)}
    else:
        activity = {**activity, 'start': start, 'end': end}
    boundary = prior[-1] if prior else initial
    axis = row.get('verified_equity_dates')
    expected = None if axis is None else [d for d in axis if start <= d <= end]
    score = score_account(objective, equity, boundary, activity, include_boundary_return=sliced,
                          expected_dates=expected)
    return {**score, 'account_path': 'continuous_slice' if sliced else 'independent_start',
            'boundary_equity': boundary, 'opening_positions': opening_positions, 'account_activity': activity}


def validation_objective(training, validation, objective):
    if training['score'] is None or validation['score'] is None or objective != 'balanced':
        return validation['score'] if training['score'] is not None else None
    tr, va = training['inputs'], validation['inputs']
    decay = max(0.0, (tr['sharpe'] - va['sharpe']) / max(abs(tr['sharpe']), .5))
    components = (.25 * _sigmoid(va['return_pct'] / 12.0) + .30 * _sigmoid(va['sharpe'])
                  + .20 * max(0.0, 1.0 - abs(va['max_drawdown_pct']) / 50.0) + .15
                  + .10 * max(0.0, 1.0 - decay))
    return round(100 * components * sqrt(min(1.0, va['activity'] / 8.0)), 4)


def score_development(row, plan, objective):
    # QD uses the training quality score as search feedback for all objectives.
    training = window_score(row, plan['train'], 'balanced', sliced=True)
    if objective != 'balanced' and training['inputs'] is not None:
        tr = training['inputs']
        weight = (1, 0, 0, 0) if objective == 'return' else (.1, .1, .7, .1)
        components = (_sigmoid(tr['return_pct']/12), _sigmoid(tr['sharpe']),
                      max(0, 1-abs(tr['max_drawdown_pct'])/50), 1)
        training['weights'] = dict(zip(('return','sharpe','drawdown','stability'), weight, strict=True))
        training['score'] = round(100 * sum(a*b for a,b in zip(weight,components,strict=True)) * sqrt(min(1, tr['activity']/8)),4)
    validation = window_score(row, plan['validation'], objective, sliced=True)
    validation['score'] = validation_objective(training, validation, objective)
    validation['rules_version'] = 'qd-0b88f90c-tsp-single-split-v1'
    if objective == 'balanced':
        validation['weights'] = dict(BALANCED_WEIGHTS)
    if validation['score'] is None and validation['unavailable_reason'] is None:
        validation['unavailable_reason'] = 'TRAINING_EVIDENCE_UNVERIFIED'
    row.update(training_scoring=training, validation_scoring=validation, qd_scoring=validation)


def select_development(rows, settings):
    eligible = [r for r in rows[1:] if r['training_scoring']['score'] is not None
                and r['training_scoring']['inputs']['activity'] > 0
                and r['validation_scoring']['score'] is not None and r['validation_scoring']['inputs']['activity'] > 0]
    eligible.sort(key=lambda r: -r['training_scoring']['score'])
    size = min(len(eligible), max(settings['top_candidates'] * 2, ceil(sqrt(len(rows) - 1))))
    ranked = eligible[:size]
    ranked.sort(key=lambda r: (r['validation_scoring']['score'], r['validation_scoring']['inputs']['max_drawdown_pct'],
                              r['validation_scoring']['inputs']['activity'], r['training_scoring']['score']), reverse=True)
    last, rank = None, None
    for index, row in enumerate(ranked, 1):
        bucket = round(row['validation_scoring']['score'], 4)
        if last != bucket:
            last, rank = bucket, index
        row['qd_scoring']['rank'] = rank
    return ranked


def improved(candidate, baseline, objective):
    if candidate is None or baseline is None or candidate['score'] is None or baseline['score'] is None:
        return None
    a, b = candidate['inputs'], baseline['inputs']
    return candidate['score'] > baseline['score'] + 1e-6 and (
        objective != 'balanced' or a['return_pct'] > b['return_pct'] + 1e-6
        or a['max_drawdown_pct'] > b['max_drawdown_pct'] + 1e-6)


def validation_signature(score):
    inputs = score['inputs']
    events = [(e['kind'], e['date'], e['symbol'], e.get('price'), e.get('quantity'),
               e.get('pnl_amount'), e.get('reason'))
              for e in score['account_activity']['events'] if e['kind'] in ('buy', 'sell')]
    return json_digest([events, round(inputs['return_pct'], 6), round(inputs['max_drawdown_pct'], 6), inputs['activity']])


def minimum_recommended_trials(search):
    limit = {'grid': 300, 'random': max(64, len(search['parameters']) * 16),
             'tpe': max(32, len(search['parameters']) * 16)}[search['method']]
    return min(search['space_size'], limit)


def recommendation_budget(search, plan):
    if plan.get('blind') is None or search['method'] == 'explicit':
        return {'status': 'not_applicable'}
    minimum = minimum_recommended_trials(search)
    maximum = search['trials']
    return {'status': 'budget_below_minimum' if maximum < minimum else 'budget_can_reach_minimum',
            'maximum_trials': maximum, 'minimum_trials': minimum}


def recommendation(search, plan, ranked, baseline, evaluated, blind, blind_base, stress):
    def metric(score, key):
        return (score.get('inputs') or {}).get(key) if score else None

    def gate(value, threshold, *, strict=False):
        return {'value': value, 'threshold': threshold, 'status': 'insufficient' if value is None else
                'passed' if (value > threshold if strict else value >= threshold) else 'not_met'}

    def boolean(value):
        return {'value': value, 'status': 'insufficient' if value is None else 'passed' if value else 'not_met'}

    objective = search['objective']
    blind_activity, blind_return = metric(blind, 'activity'), metric(blind, 'return_pct')
    blind_pass = None if blind_activity is None or blind_return is None else blind_activity > 0 and blind_return > 0
    outcome = {'blind_passed': boolean(blind_pass), 'blind_improved': boolean(improved(blind, blind_base, objective))}
    if plan['blind'] is None:
        return {'status': 'not_applicable', 'gates': {}, **{key: {'status': 'not_applicable', 'value': None} for key in outcome}}
    if search['method'] == 'explicit':
        return {'status': 'not_applicable', 'gates': {}, **outcome}
    validations = [row['validation_scoring'] for row in ranked]
    best = validations[0] if validations else None
    n = len(validations)
    # QD discrimination is computed on completed validation shortlist rows.
    # An absent shortlist is missing evidence, not a zero bucket count.
    gates = {'evaluated_trials': gate(evaluated, minimum_recommended_trials(search)),
             'validation_discrimination_activity': gate(metric(best, 'activity'), 2),
             'validation_behaviors': gate(len({validation_signature(s) for s in validations}) if n else None, min(3, n)),
             'validation_return_buckets': gate(len({round(s['inputs']['return_pct'],4) for s in validations}) if n else None, min(2, n)),
             'validation_improved': boolean(improved(best, baseline, objective)),
             'validation_activity': gate(metric(best, 'activity'), 5),
             'validation_return': gate(metric(best, 'return_pct'), 0, strict=True),
             'blind_passed': outcome['blind_passed'], 'blind_improved': outcome['blind_improved'],
             'blind_activity': gate(blind_activity, 3),
             'highest_stress_return': gate(stress[-1].get('net_return_pct'), 0, strict=True),
             'stress_complete': boolean(True if all(s['status'] == 'complete' for s in stress) else None)}
    statuses = {g['status'] for g in gates.values()}
    status = 'insufficient' if 'insufficient' in statuses else 'not_met' if 'not_met' in statuses else 'recommended'
    return {'status': status, 'gates': gates, **outcome}


def dated_config(config, window):
    return replace(config, start=date.fromisoformat(window['start']), end=date.fromisoformat(window['end']))


def cost_schedule(config, multiplier):
    commission = config.fees_pct if config.commission_pct is None else config.commission_pct
    return {'multiplier': multiplier, 'commission_pct': commission * multiplier,
            'slippage_bps': config.slippage_bps * multiplier,
            'stamp_tax_pct': config.stamp_tax_pct if config.stamp_tax_pct is not None else 0.0}


def attach_segmented_summary(rows, ranked, search, counts):
    baseline = rows[0]['qd_scoring']['score']
    for i, row in enumerate(rows):
        scoring = row['qd_scoring']
        scoring.setdefault('rank', None)
        scoring['delta_vs_baseline'] = (scoring['score'] - baseline
                                        if i and baseline is not None and scoring['score'] is not None else None)
        scoring['delta_unit'] = scoring['units']['score']
    rows[0]['search_summary'] = {
        **search, **counts, 'evaluated_candidates': len(rows) - 1, 'ranked_candidates': len(ranked),
        'stop_reason': 'candidate_limit' if len(rows) - 1 == search['trials'] else 'search_space_or_attempt_limit',
    }


def pending_stress(plan, reason='NOT_RUN'):
    return [{**fees, 'status': 'insufficient', 'reason': reason,
             'net_return_pct': None, 'delta_vs_1x_pct_points': None, 'reused': False}
            for fees in plan['stress']['fees']]


def run_diagnostics(search, plan, ranked, rows, template, evaluate, guard):
    """Once locked, neither holdout nor stress can change the winner or ranks."""
    objective = search['objective']
    winner = ranked[0] if ranked else None
    baseline = rows[0]
    stress = pending_stress(plan, 'NOT_RUN' if winner else 'NO_EVALUABLE_WINNER')
    blind = {label: {'status': 'insufficient' if plan['blind'] else 'not_applicable',
                     'reason': 'NO_EVALUABLE_WINNER' if plan['blind'] else None,
                     'scoring': None, 'run': None} for label in ('baseline', 'winner')}

    def observe(config, kind, embargo=()):
        try:
            return evaluate(config, kind, embargo), None
        except BacktestJobError as exc:
            if exc.code != 'RESEARCH_EXECUTION_FAILED':
                raise
            return None, exc.code

    winner_ref = ({'run_id': winner['run_id'], 'parameters': winner['parameters']} if winner else None)
    if winner:
        config = replace(template, params=winner['parameters'])
        unscaled, error = winner, None
        embargo = plan['embargo_dates']
        if plan['blind']:
            config = dated_config(config, plan['blind'])
            embargo = ()
            for label, subject in (('baseline', dated_config(template, plan['blind'])), ('winner', config)):
                row, reason = observe(subject, 'blind_' + label)
                scoring = window_score(row, plan['blind'], objective) if row else None
                if scoring is not None and objective == 'balanced':
                    scoring['score'] = validation_objective(scoring, scoring, objective)
                    scoring['rules_version'] = 'qd-0b88f90c-tsp-single-split-v1'
                    scoring['weights'] = dict(BALANCED_WEIGHTS)
                blind[label] = {'status': 'complete' if scoring and scoring['score'] is not None else 'insufficient',
                                'reason': scoring['unavailable_reason'] if scoring else reason,
                                'scoring': scoring, 'run': row}
                if label == 'winner':
                    unscaled, error = row, reason
        for stage in stress:
            guard.checkpoint()
            if stage['multiplier'] == 1:
                # The retained run is exactly this account, interval, parameters, fees and embargo.
                row, reason = unscaled, error
                stage['reused'] = row is not None
            else:
                scaled = replace(config, commission_pct=stage['commission_pct'], slippage_bps=stage['slippage_bps'])
                row, reason = observe(scaled, 'cost_stress', embargo)
            score = window_score(row, plan['stress']['window'], 'return') if row else None
            value = score['inputs']['return_pct'] if score and score['inputs'] is not None else None
            anchor = stress[0]['net_return_pct'] if stage['multiplier'] != 1 else value
            stage.update(status='complete' if value is not None else 'insufficient',
                         reason=score['unavailable_reason'] if score else reason,
                         run_id=row['run_id'] if row else None, net_return_pct=value,
                         delta_vs_1x_pct_points=value - anchor if value is not None and anchor is not None else None)
            guard.note_diagnostics(stress)
    else:
        guard.note_diagnostics(stress)
    return {'plan': plan, 'locked_winner': winner_ref, 'shortlist': [row['run_id'] for row in ranked],
            'development_baseline_improved': improved(winner['qd_scoring'] if winner else None,
                                                      baseline['qd_scoring'], objective),
            'holdout': blind, 'cost_stress': stress,
            'recommendation': recommendation(search, plan, ranked, baseline['qd_scoring'], len(rows) - 1,
                                             (blind['winner'] or {}).get('scoring'),
                                             (blind['baseline'] or {}).get('scoring'), stress)}
