import polars as pl
import pytest

from app.backtest.signal_thresholds import (
    coarse_points,
    identify_thresholds,
    refine_points,
    with_thresholds,
)


def test_only_explicit_continuous_inequalities_are_varied():
    signal = {
        "id": "test", "name": "Test", "kind": "both", "conditions": [
            {"left": "rsi_14", "op": "<", "right": "30", "leftDays": 2},
            {"left": "raw_close", "op": ">", "right": 0},
            {"left": "rsi_14", "op": "!=", "right": -1},
            {"left": "close", "op": ">", "right": "field:ma10"},
            {"left": "consecutive_limit_ups", "op": ">=", "right": 2},
        ],
    }
    threshold, = identify_thresholds(signal)
    assert (threshold.index, threshold.field, threshold.original, threshold.offset) == (0, "rsi_14", 30, 2)
    assert coarse_points(threshold, pl.Series([10.0, 50.0, float("nan"), None])) == (14, 20, 30, 40, 46)
    assert coarse_points(threshold, pl.Series([1, 1])) == (30,)
    variant = with_thresholds(signal, {0: 25})
    assert variant["conditions"][0] == {**signal["conditions"][0], "right": 25}
    assert variant["conditions"][1:] == signal["conditions"][1:]
    assert signal["conditions"][0]["right"] == "30"
    with pytest.raises(ValueError, match="已识别"):
        with_thresholds(signal, {1: 10})


def test_refinement_does_not_chase_isolated_peaks():
    # 20 号点没有可用样本、50 号点已经转负: 只有 30~40 同为正的相邻区间才取中点。
    scores = {10: 0.12, 20: None, 30: 0.03, 40: 0.04, 50: -0.01}
    assert refine_points(scores) == (35,)


def test_scan_shortlist_does_not_depend_on_review_prices():
    from datetime import date, timedelta

    from app.backtest.signal_assessment import SignalAssessmentRules
    from app.backtest.signal_thresholds import ScanRules, scan_thresholds

    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(25)]
    signal = {'id': 'test', 'name': 'Test', 'kind': 'both', 'conditions': [
        {'left': 'rsi_14', 'op': '>', 'right': 30},
    ]}
    rows = [{'symbol': symbol, 'date': day, 'eligible': True, 'entry_open': 10.,
             'rsi_14': 90. if symbol == 'A' and i in {3, 8, 16, 20} else (10. if symbol == 'A' else 20.),
             'closing_value': 12. if symbol == 'A' and i in {6, 11, 19, 23} else 10.}
            for symbol in ('A', 'B') for i, day in enumerate(days)]
    facts = pl.DataFrame(rows)
    args = {'train_start': days[0], 'validation_segments': [(days[14], days[-1])],
            'rules': SignalAssessmentRules(1, 1, .9, 1),
            'limits': ScanRules(1, 0, 2)}
    base = scan_thresholds(signal, facts, days, **args)
    assert base['status'] == 'completed' and 0 < len(base['variants']) <= 2
    assert all(v['assessment']['validation']['3']['mean'] > 0 for v in base['variants'])
    changed = facts.with_columns(pl.when((pl.col('date') >= days[14]) & (pl.col('closing_value') > 10))
                                .then(8.).otherwise(pl.col('closing_value')).alias('closing_value'))
    other = scan_thresholds(signal, changed, days, **args)
    # The shortlist is searched on training facts only, so it survives a validation-only change.
    assert [v['thresholds'] for v in base['variants']] == [v['thresholds'] for v in other['variants']]
    assert all(v['assessment']['validation']['3']['mean'] < 0 for v in other['variants'])
    assert all(v['assessment']['train']['mean'] > 0 for v in other['variants'])
    assert signal['conditions'][0]['right'] == 30
