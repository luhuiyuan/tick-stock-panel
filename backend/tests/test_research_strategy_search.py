from math import sqrt
from statistics import mean, pstdev

import pytest

from app.services.research_qd_objectives import score_account
from app.services.research_strategy_search import attach_ranking, auto_search, strategy_search_plan


def domain():
    return {'parameters': {
        'x': {'type': 'int', 'min': 0, 'max': 39, 'step': 2, 'baseline': 0, 'optimizable': True},
        'y': {'type': 'select', 'options': ['a', 'q', 'z'], 'baseline': 'a', 'optimizable': True},
    }}


@pytest.mark.parametrize('method', ['grid', 'random', 'tpe'])
def test_search_repeats_seed_and_does_not_evaluate_rejections_or_duplicates(method):
    d = domain()
    settings = strategy_search_plan({'search_parameters': ['x', 'y'], 'search_method': method,
                                     'trials': 8, 'seed': 0}, d)

    def run():
        accepted, checks = [], []

        def evaluate(params):
            accepted.append(params)
            return {'qd_scoring': {'score': params['x'] if params['y'] != 'z' else None}}

        rows, counts = auto_search(settings, d, evaluate, lambda p: p if p['x'] != 2 else None,
                                   lambda: checks.append(True))
        assert len(accepted) == len(rows) == 8
        assert len(checks) == counts['attempted'] == len(rows) + counts['duplicate_or_baseline'] + counts['rejected']
        assert len({(p['x'], p['y']) for p in accepted}) == len(accepted)
        assert all(p != {'x': 0, 'y': 'a'} and p['x'] % 2 == 0 and p['x'] <= 38 for p in accepted)
        return accepted, counts

    assert run() == run()


def test_small_space_excludes_baseline_and_cannot_hide_rejection():
    d = domain()
    settings = strategy_search_plan({'search_parameters': ['y'], 'search_method': 'grid', 'trials': 8}, d)
    assert settings['trials'] == 2
    rows, counts = auto_search(settings, d, lambda p: {'qd_scoring': {'score': 4}},
                               lambda p: p if p['y'] != 'z' else None, lambda: None)
    assert len(rows) == counts['rejected'] == counts['duplicate_or_baseline'] == 1


@pytest.mark.parametrize('request_data', [
    {'candidates': [{'x': 2}, {'x': 2, 'y': 'a'}]},
    {'candidates': [{'x': 39}]},
    {'candidates': [{'x': 2}], 'seed': 2},
    {'search_parameters': ['x'], 'search_method': 'tpe', 'trials': True},
    {'search_parameters': ['x'], 'search_method': 'random', 'trials': 9},
    {'candidates': [{'x': 2}], 'objective': 'sharpe'},
])
def test_reject_invalid_search_contract(request_data):
    with pytest.raises(ValueError):
        strategy_search_plan(request_data, domain())


def test_qd_score_units_drawdown_sharpe_activity_and_missing_evidence():
    dates = ['2025-01-02', '2025-01-03', '2025-01-06']
    activity = {'start': dates[0], 'end': dates[-1], 'dates': dates, 'coverage': 'complete',
                'events': [{'kind': 'sell', 'pnl_amount': 1.0}, {'kind': 'terminal_settlement'}],
                'closed_trades': 1, 'successful_executions': 2, 'activity': 2}
    equity = [{'date': d, 'value': v} for d, v in zip(dates, [100, 90, 110], strict=True)]
    result = score_account('return', equity, 100, activity)
    r = [-.1, 110/90-1]
    assert result['score'] == pytest.approx(10)
    assert result['inputs']['max_drawdown_pct'] == pytest.approx(-10)
    assert result['inputs']['sharpe'] == pytest.approx(mean(r) / pstdev(r) * sqrt(252))
    assert result['inputs']['win_rate_pct'] == 100
    assert result['inputs']['activity'] == 2
    assert score_account('drawdown', equity, 100, activity)['score'] == pytest.approx(-10)
    assert score_account('drawdown', equity, 125, activity)['score'] == pytest.approx(-1012)
    quality = score_account('balanced', equity, 100, activity)['score']
    assert quality == pytest.approx(2 * score_account('balanced', equity, 100, {**activity, 'activity': .5})['score'], abs=.0002)
    missing = score_account('balanced', equity, 100, {**activity, 'coverage': 'insufficient'})
    assert missing['score'] is None and missing['unavailable_reason'] == 'ACCOUNT_ACTIVITY_UNVERIFIED'
    rows = [{'qd_scoring': score} for score in (result, missing, {**result, 'score': 20.0})]
    attach_ranking(rows, {'trials': 2}, {})
    assert rows[1]['qd_scoring']['rank'] is None
    assert rows[2]['qd_scoring']['rank'] == 1
    assert rows[2]['qd_scoring']['delta_vs_baseline'] == pytest.approx(10)
