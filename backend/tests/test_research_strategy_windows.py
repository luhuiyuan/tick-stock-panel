from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

from app.backtest.strategy import StrategyBacktestConfig, _apply_research_embargo
from app.services.backtest_job_store import BacktestJobError
from app.services.research_strategy_windows import (
    MULTIPLIERS,
    cost_schedule,
    evaluation_settings,
    freeze_windows,
    recommendation,
    recommendation_budget,
    run_diagnostics,
    select_development,
    validation_objective,
    window_score,
)


def axis(n):
    return [str(date(2025, 1, 1) + timedelta(days=i)) for i in range(n)]


def split(days, **overrides):
    return freeze_windows(evaluation_settings({'evaluation_mode': 'segmented', **overrides}), days)


def test_frozen_axis_does_not_shrink_or_fall_back():
    days = axis(104)
    plan = split(days, embargo_bars=2)
    assert plan['train'] == {'start': days[0], 'end': days[49], 'bars': 50}
    assert plan['validation']['start'] == days[52]
    assert plan['development']['end'] == days[81]
    assert plan['embargo_dates'] == days[50:52]
    assert plan['blind_embargo_dates'] == days[82:84]
    assert plan['blind'] == plan['stress']['window'] == {'start': days[84], 'end': days[-1], 'bars': 20}
    assert split(days, blind_ratio=0)['stress']['window'] == plan['full']
    with pytest.raises(ValueError, match='不足'):
        split(axis(89))
    with pytest.raises(ValueError, match='不足'):
        freeze_windows(evaluation_settings({'evaluation_mode': 'segmented'}), days, warmup=90)
    with pytest.raises(ValueError, match='整段'):
        evaluation_settings({'embargo_bars': 1})


def test_execution_mask_blocks_inside_and_sparse_jump_without_touching_tradability(monkeypatch):
    import app.backtest.strategy as native

    matrix = SimpleNamespace(tradable=np.ones((5, 2)))
    signal_time = np.array([[-1,-1], [0,0], [1,-1], [1,2], [3,3]], dtype=np.int32)
    for side in ('entry', 'exit'):
        setattr(matrix, side, (signal_time >= 0).astype(np.uint8))
        setattr(matrix, side + '_signal_time', signal_time)
        setattr(matrix, side + '_signal_code', (signal_time >= 0).astype(np.int16))
    monkeypatch.setattr(native, 'replace', lambda old, **changes: SimpleNamespace(**(vars(old) | changes)))
    masked = _apply_research_embargo(matrix, np.array([1,1,0,1,1], dtype=bool))
    assert masked.entry.tolist() == [[0,0], [1,1], [0,0], [0,0], [1,1]]
    assert np.array_equal(masked.exit, masked.entry)
    assert masked.entry_signal_time[2:4].tolist() == [[-1,-1], [-1,-1]]
    assert masked.exit_signal_code[2:4].tolist() == [[-1,-1], [-1,-1]]
    assert masked.entry.dtype == np.uint8 and not masked.entry.flags.writeable
    assert masked.tradable is matrix.tradable and matrix.entry.sum() == 7


def test_continuous_slice_carries_cash_equity_and_position_not_buy_count():
    days = axis(4)
    events = [{'kind': 'buy', 'symbol': 'A', 'date': days[0]},
              {'kind': 'sell', 'symbol': 'A', 'date': days[3], 'pnl_amount': 20}]
    row = {'config': {'initial_capital': 100}, 'account_activity': {'coverage': 'complete', 'dates': days, 'events': events},
           'equity_curve': [{'date': day, 'value': value} for day, value in zip(days, [100,110,115,120], strict=True)]}
    score = window_score(row, {'start': days[2], 'end': days[3]}, 'return', sliced=True)
    assert score['boundary_equity'] == 110
    assert score['opening_positions'] == ['A'] and score['account_path'] == 'continuous_slice'
    assert score['inputs']['return_pct'] == pytest.approx((120/110-1)*100)
    assert score['inputs']['closed_trades'] == score['inputs']['activity'] == 1
    assert score['account_activity']['events'] == events[1:]
    row['account_activity']['coverage'] = 'insufficient'
    score = window_score(row, {'start': days[2], 'end': days[3]}, 'return', sliced=True)
    assert score['inputs'] is score['opening_positions'] is None


def result_score(ret, n=6, symbol='A'):
    return {'score': ret, 'inputs': {'return_pct': ret, 'max_drawdown_pct': -5, 'activity': n, 'sharpe': 0},
            'account_activity': {'events': [{'kind': 'buy', 'date': '2025-01-01', 'symbol': symbol,
                                             'price': 20., 'quantity': 100}]}}


def test_recommendation_separates_thresholds_and_evidence():
    plan = split(axis(100))
    search = {'method': 'grid', 'parameters': ['a'], 'space_size': 3, 'objective': 'return'}
    baseline = result_score(1)
    ranked = [{'validation_scoring': result_score(ret)} for ret in (10, 9, 3)]
    stress = [{'status': 'complete', 'net_return_pct': 2} for _ in MULTIPLIERS]
    blind = result_score(5)

    def verdict(**changed):
        args = dict(search=search, plan=plan, ranked=ranked, baseline=baseline, evaluated=3,
                    blind=blind, blind_base=baseline, stress=stress)
        return recommendation(**(args | changed))

    assert verdict()['status'] == 'recommended'
    large = verdict(search=search | {'space_size': 150}, evaluated=8)
    assert large['gates']['evaluated_trials']['threshold'] == 150 and large['status'] == 'not_met'
    stress[-1]['net_return_pct'] = 0
    low = verdict()
    assert low['blind_passed']['value'] and low['blind_improved']['value'] and low['status'] == 'not_met'
    stress[-1].update(status='insufficient', net_return_pct=None)
    assert verdict()['status'] == 'insufficient'
    assert verdict(blind=None)['blind_passed']['status'] == 'insufficient'
    assert verdict(blind=result_score(0, n=0))['blind_passed']['status'] == 'not_met'
    assert verdict(search=search | {'method': 'explicit'})['status'] == 'not_applicable'
    assert verdict(plan=split(axis(100), blind_ratio=0))['status'] == 'not_applicable'
    assert verdict(ranked=[])['gates']['validation_behaviors']['status'] == 'insufficient'


def test_balanced_holdout_uses_qd_composite_not_full_training_score():
    score = result_score(0, n=8)
    assert validation_objective(score, score, 'balanced') == 70.5


def test_rank_locks_then_diagnostics_never_replace_winner():
    days = axis(100)
    plan = split(days)
    search = {'objective': 'return', 'method': 'explicit'}
    config = StrategyBacktestConfig('test', ['A'], date.fromisoformat(days[0]), date.fromisoformat(days[-1]),
                                    params={'n': 0}, commission_pct=0.001, stamp_tax_pct=0.0005)
    plan['stress']['fees'] = [cost_schedule(config, m) for m in MULTIPLIERS]

    def dev(n, train, val):
        return {'run_id': str(n), 'parameters': {'n': n}, 'training_scoring': result_score(train),
                'validation_scoring': result_score(val), 'qd_scoring': result_score(val)}

    rows = [dev(0, 1, 1), dev(1, 12, 4), dev(2, 5, 7)]
    ranked = select_development(rows, plan)
    assert [r['run_id'] for r in ranked] == ['2', '1']
    calls = []

    def evaluate(config, kind, embargo):
        calls.append((config.params['n'], kind, config.commission_pct, config.slippage_bps))
        assert not embargo and str(config.start) == plan['blind']['start'] and str(config.end) == days[-1]
        assert config.stamp_tax_pct == 0.0005
        if config.commission_pct == .002:
            raise BacktestJobError('RESEARCH_EXECUTION_FAILED', 'test missing stage')
        dates = days[-20:]
        # Winner underperforms on the holdout; no promotion of a different candidate.
        return {'run_id': str(len(calls)), 'config': {'initial_capital': 100},
                'equity_curve': [{'date': d, 'value': 100 + (-1 if config.params['n'] else 1)*i/10}
                                 for i, d in enumerate(dates)],
                'account_activity': {'coverage': 'complete', 'dates': dates, 'events': []}}

    guard = SimpleNamespace(checkpoint=lambda: None, note_diagnostics=lambda _: None)
    report = run_diagnostics(search, plan, ranked, rows, config, evaluate, guard)
    assert report['shortlist'] == ['2', '1'] and report['locked_winner']['parameters'] == {'n': 2}
    assert report['recommendation']['blind_improved']['value'] is False
    assert calls == [(0,'blind_baseline',.001,5.), (2,'blind_winner',.001,5.), (2,'cost_stress',.0015,7.5),
                     (2,'cost_stress',.002,10.), (2,'cost_stress',.003,15.)]
    a,b,c,d = report['cost_stress']
    assert a['reused'] and a['delta_vs_1x_pct_points'] == b['delta_vs_1x_pct_points'] == 0
    assert c['status'] == 'insufficient' and c['net_return_pct'] is None and d['status'] == 'complete'
    report = run_diagnostics(search, plan, [], rows, config, pytest.fail, guard)
    assert all(stage['reason'] == 'NO_EVALUABLE_WINNER' for stage in report['cost_stress'])


def test_recommendation_budget_uses_effective_trials_without_lowering_threshold():
    search = {'method': 'tpe', 'parameters': ['a'], 'space_size': 100, 'trials': 8}
    assert recommendation_budget(search, {'blind': {'bars': 20}}) == {
        'status': 'budget_below_minimum', 'maximum_trials': 8, 'minimum_trials': 32,
    }
    assert recommendation_budget(search, {'blind': None}) == {'status': 'not_applicable'}
    assert recommendation_budget({'method': 'explicit'}, {'blind': {'bars': 20}}) == {'status': 'not_applicable'}
    assert recommendation_budget({**search, 'space_size': 4}, {'blind': {'bars': 20}})['status'] == 'budget_can_reach_minimum'
