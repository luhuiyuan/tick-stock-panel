from dataclasses import replace
from datetime import date
from threading import Event

import numpy as np
import polars as pl
import pytest
from tivelo_backtest.legacy.simulator import (
    LegacySimulator,
    MatcherConfig,
    SimulationOptions,
)
from tivelo_backtest.research.matrix import build_market_matrix

from app.services.research_account_activity import project_account_activity

# These integration cases require an upstream same-run account event sink.
from tivelo_backtest.legacy import simulator

if not hasattr(simulator, "AccountActivity") or "activity_sink" not in SimulationOptions.__dataclass_fields__:
    pytest.skip("Tivelo does not expose same-run account activity", allow_module_level=True)

AccountActivity = simulator.AccountActivity

DAYS = [date(2025, 1, day) for day in (2, 3, 6, 7)]
AXIS = tuple(map(str, DAYS))


def matrix(*, blocked=(), entry=True, exit_signal=False):
    frame = pl.DataFrame({
        'symbol': ['400001.SH'] * 4, 'date': DAYS,
        **{col: [10., 10., 9., 9.] for col in ('open', 'high', 'low', 'close')},
        'volume': [1000.] * 4, 'signal_limit_down': [i in blocked for i in range(4)],
    })
    return build_market_matrix(
        frame, pl.Series([entry, False, False, False]), pl.Series([False, False, exit_signal, False]),
        entry_delay_bars=0, exit_delay_bars=0,
    )


def run(prepared, *, cancel=None, exit_fill='close_t'):
    simulator = LegacySimulator()
    config = MatcherConfig(
        matching='close_t', exit_fill=exit_fill, max_positions=1, initial_capital=1100,
        commission_pct=0, stamp_tax_pct=0, slippage_bps=0,
    )
    options = SimulationOptions(include_monte_carlo=False)
    captured = []
    native = simulator.simulate_market_matrix(prepared, config, cancel_event=cancel, options=options)
    research = simulator.simulate_market_matrix(
        prepared, config, cancel_event=cancel, options=replace(options, activity_sink=captured.append),
    )
    assert native.trades == research.trades
    assert native.equity_curve == research.equity_curve
    assert native.drawdown_curve == research.drawdown_curve
    assert native.per_symbol_stats == research.per_symbol_stats
    assert {k: v for k, v in native.stats.items() if k != 'statistics_ms'} == {
        k: v for k, v in research.stats.items() if k != 'statistics_ms'
    }
    assert len(captured) <= 1
    return research, captured[0] if captured else None


def project(evidence, begin=0, end=3):
    return project_account_activity(evidence, start=AXIS[begin], end=AXIS[end], expected_dates=AXIS)


def test_deferred_exit_is_counted_only_at_success_and_split_from_training_buy():
    result, evidence = run(matrix(blocked=(2,), exit_signal=True))
    (trade,) = result.trades
    assert trade.blocked_exit_days == 1
    assert trade.exit_signal_date == AXIS[2]
    training, blocked, validation = project(evidence, 0, 1), project(evidence, 2, 2), project(evidence, 3, 3)
    assert (training['successful_executions'], training['closed_trades'], training['activity']) == (1, 0, 1)
    assert (blocked['coverage'], blocked['activity']) == ('complete', 0)
    assert (validation['successful_executions'], validation['closed_trades'], validation['activity']) == (1, 1, 1)
    assert [(event['date'], event['kind'], event['deferred']) for event in validation['events']] == [(AXIS[3], 'sell', True)]


@pytest.mark.parametrize('blocked', [False, True])
def test_matched_and_fallback_terminal_events_with_same_native_reason(blocked):
    result, evidence = run(matrix(blocked=(3,) if blocked else ()))
    assert result.trades[0].exit_reason == 'end'
    assert result.stats['n_trades'] == 1
    last = project(evidence, 3, 3)
    if blocked:
        assert (last['successful_executions'], last['closed_trades'], last['activity'], last['terminal_settlements']) == (0, 0, 0, 1)
        assert last['events'][0]['price_date'] == AXIS[3]
    else:
        assert (last['successful_executions'], last['closed_trades'], last['activity'], last['terminal_settlements']) == (1, 1, 1, 0)


def test_fallback_is_at_window_end_even_if_priced_on_earlier_day():
    prepared = matrix()
    closes = prepared.close.copy()
    closes[-1, 0] = np.nan
    result, evidence = run(replace(prepared, close=closes))
    assert result.trades[0].exit_date == AXIS[2]
    assert project(evidence, 2, 2)['terminal_settlements'] == 0
    (settlement,) = project(evidence, 3, 3)['events']
    assert (settlement['kind'], settlement['date'], settlement['price_date']) == ('terminal_settlement', AXIS[3], AXIS[2])


def test_open_valuation_has_no_sell_or_closed_trade():
    prepared = matrix()
    result, evidence = run(replace(prepared, open=np.full_like(prepared.open, np.nan)), exit_fill='open_t+1')
    assert result.equity_curve[-1]['positions'] == 1
    assert not result.trades
    whole = project(evidence)
    assert (whole['successful_executions'], whole['closed_trades'], whole['open_positions']) == (1, 0, 1)
    assert [event['kind'] for event in whole['events']] == ['buy', 'open_position']


def test_zero_evidence_is_distinct_from_absent_partial_or_cancelled():
    _, evidence = run(matrix(entry=False))
    assert project(evidence)['coverage'] == 'complete'
    assert project(evidence)['activity'] == 0
    cancel = Event()
    cancel.set()
    _, cancelled = run(matrix(), cancel=cancel)
    for missing in (None, cancelled, AccountActivity(AXIS[:-1], ())):
        result = project(missing)
        assert result['coverage'] == 'insufficient'
        assert result['activity'] is None
        assert result['events'] is None


def test_embargo_does_not_disable_native_protective_exit():
    from app.backtest.strategy import _apply_research_embargo

    prepared = _apply_research_embargo(matrix(), np.array([True, True, False, True]))
    evidence = []
    result = LegacySimulator().simulate_market_matrix(
        prepared, MatcherConfig(matching='close_t', stop_loss_pct=.05, initial_capital=1100, max_positions=1,
                                commission_pct=0, slippage_bps=0),
        options=SimulationOptions(include_monte_carlo=False, activity_sink=evidence.append),
    )
    assert [(t.exit_reason, str(t.exit_date)) for t in result.trades] == [('stop_loss', AXIS[2])]
    assert project(evidence[0], 2, 2)['successful_executions'] == 1
