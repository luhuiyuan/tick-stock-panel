import pytest

from app.services.research_qd_objectives import score_account


@pytest.mark.parametrize('objective, expected', [('return', 10), ('drawdown', -10)])
def test_upstream_equity_objective_requires_frozen_axis_not_trade_events(objective, expected):
    dates = ['2026-01-05', '2026-01-06', '2026-01-07']
    equity = [{'date': day, 'value': value} for day, value in zip(dates, [100, 90, 110], strict=True)]
    activity = {'start': dates[0], 'end': dates[-1], 'coverage': 'insufficient',
                'activity': None, 'closed_trades': None, 'successful_executions': None}
    result = score_account(objective, equity, 100, activity, expected_dates=dates)
    assert result['score'] == pytest.approx(expected)
    assert result['inputs']['win_rate_pct'] is None
    assert result['inputs']['successful_executions'] is None
    for incomplete in ([], equity[:2], list(reversed(equity))):
        rejected = score_account(objective, incomplete, 100, activity, expected_dates=dates)
        assert rejected['score'] is None
        assert rejected['unavailable_reason'] == 'ACCOUNT_EQUITY_UNVERIFIED'
    balanced = score_account('balanced', equity, 100, activity, expected_dates=dates)
    assert balanced['unavailable_reason'] == 'ACCOUNT_ACTIVITY_UNVERIFIED'
