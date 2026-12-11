from datetime import date, timedelta

import polars as pl
import pytest
from pydantic import ValidationError

from app.services.backtest_job_store import BacktestJobError
from app.services.research_factor_exploration import (
    Exploration,
    compile_drafts,
    evaluate,
    group_period,
    open_values,
    prepare,
    prepare_rows,
)

SYMS = ['A', 'B', 'C', 'D']
AXIS = [str(date(2025, 1, 1) + timedelta(days=i)) for i in range(16)]


def settings(**kwargs):
    return Exploration.model_validate({'holding_period': 2, 'directions': {'f': 'positive', 'g': 'positive'}, **kwargs})


def series():
    return {day: {sym: {'open': (1.02 + .03*i)**t, 'f': -i, 'g': i}
                  for i, sym in enumerate(SYMS)} for t, day in enumerate(AXIS)}


def test_normalize_combinations_and_reject_search_zero_and_unknown_members():
    plan = prepare(settings(combinations=[{'f': 1, 'g': 2}, {'g': 4, 'f': 2}]), ['g', 'f'], SYMS, AXIS)
    assert plan['duplicate_combinations'] == 1 and len(plan['candidates']) == 3
    assert [x['weight_fraction'] for x in plan['candidates'][2]['members']] == ['1/3', '2/3']
    with pytest.raises(ValidationError):
        settings(combinations=[{'f': 0, 'g': 1}])
    with pytest.raises(ValidationError):
        settings(search_method='tpe')
    with pytest.raises(ValueError, match='成分'):
        prepare(settings(combinations=[{'f': 1, 'h': 1}]), ['g', 'f'], SYMS, AXIS)


def test_labels_and_missingness_do_not_jump_or_reweight():
    plan = prepare(settings(combinations=[{'f': 1, 'g': 2}]), ['f', 'g'], SYMS, AXIS)
    rows = series()
    rows[AXIS[1]]['B']['open'] = None
    rows[AXIS[0]]['D']['g'] = None
    one, _, combined = [evaluate(c, plan, rows) for c in plan['candidates']]
    assert plan['labels'][0]['entry'] == AXIS[1] and plan['labels'][0]['exit'] == AXIS[3]
    assert one['periods'][0]['missing_price_symbols'] == ['B']
    assert one['periods'][0]['forward_returns']['C'] == pytest.approx(1.08**2-1)
    assert one['periods'][0]['rank_ic'] == pytest.approx(-1)
    assert 'D' in one['periods'][0]['factor_values'] and 'D' not in combined['periods'][0]['factor_values']
    assert combined['periods'][0]['factor_values']['A'] == pytest.approx(1/3 + (1/3)*(2/3))
    assert combined['periods'][0]['rank_ic'] is None
    assert combined['coverage']['expected'] == one['coverage']['expected'] == 28
    assert combined['coverage']['valid_factor_and_label'] == one['coverage']['valid_factor_and_label'] - 1
    assert combined['out_of_window_observations'] == 4
    assert one['training_diagnostic']['boundary_excluded_observations'] == 8


def test_direction_diagnostic_does_not_flip_single_or_combination_and_ties_use_average():
    plan = prepare(settings(combinations=[{'f': 2, 'g': 1}]), ['f', 'g'], SYMS, AXIS)
    one, _, combined = [evaluate(c, plan, series()) for c in plan['candidates']]
    assert one['training_diagnostic']['suggested_direction'] == 'negative'
    assert one['candidate']['direction'] == 'positive'
    assert one['periods'][0]['groups'][-1]['weights'] == {'A': .5, 'B': .5}
    assert combined['training_diagnostic']['suggested_direction'] == 'negative'
    assert combined['periods'][0]['groups'][-1]['weights'] == one['periods'][0]['groups'][-1]['weights']
    rows = series()
    rows[AXIS[0]]['A']['f'] = rows[AXIS[0]]['B']['f']
    assert evaluate(plan['candidates'][0], plan, rows)['periods'][0]['rank_ic'] == pytest.approx(-.94868329805)


def test_group_cost_build_partial_rotation_and_no_trade():
    costs = {'commission_pct': .001, 'slippage_bps': 10., 'stamp_tax_pct': .002, 'stamp_tax_symbols': ['A', 'C']}
    old = {'A': .5, 'B': .5}
    initial = group_period({}, old, .1, costs)
    assert initial['turnover'] == 1 and initial['qd_cost'] == .002 and initial['stamp_tax'] == 0
    rotated = group_period(old, {'B': .5, 'C': .5}, .1, costs)
    assert rotated['turnover'] == .5 and rotated['qd_cost'] == .002
    assert rotated['taxable_sell_turnover'] == .5 and rotated['stamp_tax'] == .001
    assert rotated['a_share_net_return'] == pytest.approx(rotated['qd_net_return'] - .001)
    exempt = group_period(old, {'A': .5, 'C': .5}, .1, costs)
    assert exempt['stamp_tax'] == 0
    assert group_period(old, old, .1, costs)['stamp_tax'] == 0
    assert 'a_share_net_return' not in group_period(old, old, .1, costs | {'stamp_tax_pct': None})


def test_bound_draft_executes_without_registry_write_and_rejects_unknown_input():
    from app.factors.registry import get_factor

    before = get_factor('draft_test')
    draft = {'draft_test': {'formula': 'close * p_scale', 'parameters': {'p_scale': 3.}}}
    compiled, roots = compile_drafts(draft, {'close'})
    data = pl.DataFrame({'symbol': ['A'], 'date': [date(2025, 1, 1)], 'close': [2.]})
    assert prepare_rows(open_values(data, compiled))['2025-01-01']['A']['draft_test'] == 6
    assert roots == {'close'} and get_factor('draft_test') is before is None
    with pytest.raises(BacktestJobError) as bad:
        compile_drafts({'draft_bad': {'formula': 'close * nonexistent_column', 'parameters': {}}}, {'close'})
    assert bad.value.code == 'RESEARCH_DSL_INVALID'
    with pytest.raises(BacktestJobError) as unsupported:
        compile_drafts(draft, set())
    assert unsupported.value.code == 'RESEARCH_DEPENDENCIES_UNVERIFIED'
