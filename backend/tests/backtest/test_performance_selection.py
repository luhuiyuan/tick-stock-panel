import pytest

from app.backtest.performance_selection import SelectionRules, evaluate_candidate


def _report(avg=0.03, count=120, *, kind='candidate_execution'):
    return {'stats': {'mode': 'full', 'full_kind': kind, 'avg_return': avg, 'median_return': 0.01,
                      'n_trades': count, 'n_days': 25, 'avg_duration': 3, 'win_rate': 0.7, 'profit_factor': None}}


@pytest.mark.parametrize(('report', 'expected'), [
    (_report(), 'passed'), (_report(count=5), 'not_passed'), (_report(avg=0.01), 'not_passed'),
    (_report(kind='forward_return'), 'insufficient_evidence'),
])
def test_candidate_is_screened_against_both_single_signal_reports(report, expected):
    rules = SelectionRules(10, 10, 0.005, 0, 0.008, 0.05)
    result = evaluate_candidate(report, [_report(0.01), _report(0.03)], signal_count=2, rules=rules)
    assert result['status'] == expected
    if expected == 'passed':
        assert result['metrics']['profit_factor'] is None
        assert len(result['comparisons']) == 8
