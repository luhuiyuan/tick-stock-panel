from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import HTTPException

from app.api.research_tasks import invoke
from app.indicators import pipeline
from app.market_time import CN_TZ
from app.services import research_native_adapters as native
from app.services.backtest_job_store import BacktestJobError
from app.services.research_discovery import latest_research_end
from app.services.research_plan import EvaluationBudget
from app.services.research_strategy_search import strategy_search_plan
from app.strategy.engine import StrategyEngine


def make_panel(days, closes, symbol='600000.SH'):
    return pl.DataFrame({'date': days, 'symbol': [symbol] * len(days),
                         **dict.fromkeys(('open', 'high', 'low', 'close', 'raw_open',
                                          'raw_high', 'raw_low', 'raw_close'), closes),
                         'volume': [100.] * len(days), 'amount': [10000.] * len(days)})


def test_warmup_is_per_symbol_distinct_and_excludes_halts():
    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(5)]
    first = make_panel(days, [10.] * 5)
    second = make_panel(days[1:], [10.] * 4, '600001.SH').with_columns(
        pl.when(pl.col('date') == days[2]).then(0.).otherwise(pl.col(c)).alias(c)
        for c in ('volume', 'amount'))
    panel = pl.concat([first, second, second.head(1)])
    source = SimpleNamespace(scope=SimpleNamespace(start=days[0]), read_panel=lambda *_: panel)
    inputs = SimpleNamespace(start=days[4], end=days[4], symbols=['600000.SH', '600001.SH'])
    available = native._available_warmup(native._strategy_panel(source, inputs), inputs)
    assert available == 2
    strategy = SimpleNamespace(matrix_strategy=SimpleNamespace(required_warmup_bars=lambda p: p['lookback']))
    assert native._require_warmup(strategy, SimpleNamespace(params={'lookback': 2}), available) == 2
    with pytest.raises(HTTPException) as error:
        invoke(native._require_warmup, strategy, SimpleNamespace(params={'lookback': 3}), available)
    assert error.value.status_code == 422
    assert error.value.detail['code'] == 'RESEARCH_DEPENDENCIES_UNVERIFIED'
    assert error.value.detail['missing'] == ['warmup']


def test_long_strategy_prefix_does_not_consume_formal_span():
    start, end = date(2026, 5, 22), date(2026, 11, 20)
    scope_start = start - timedelta(days=900)
    days = [start - timedelta(days=i) for i in range(1, 731) if (start - timedelta(days=i)).weekday() < 5]
    panel = make_panel([*sorted(days[-262:]), start, end], [10.] * 264)
    calls = []

    def read(_repo, _symbols, lower, upper, _fields):
        calls.append((lower, upper))
        return panel.filter(pl.col('date').is_between(lower, upper))

    source = SimpleNamespace(scope=SimpleNamespace(start=scope_start, end=end), read_panel=read,
                             as_of=datetime(2026, 11, 21, tzinfo=CN_TZ))
    inputs = SimpleNamespace(start=start, end=end, symbols=['600000.SH'])
    assert latest_research_end(source) < end
    assert latest_research_end(source, strategy_start=start) == end
    assert native._available_warmup(native._strategy_panel(source, inputs), inputs) == 262
    assert calls == [(start - timedelta(days=730), end)]


def test_frozen_derived_columns_match_ordinary_formula_before_slicing(monkeypatch):
    days = [date(2025, 3, 1) + timedelta(days=i) for i in range(13)]
    panel = make_panel(days, [10.] * 9 + [11., 12.1, 13.31, 13.])
    instruments = pl.DataFrame({'symbol': ['600000.SH'], 'name': ['普通股票'],
                                'listing_date': ['2000-01-01'], 'as_of': [date(2025, 4, 1)]})
    expected = pipeline.compute_indicators(panel, {'ma10', 'kdj_j'})
    expected = pipeline.compute_limit_signals(expected, instruments, needed={'consecutive_limit_ups'})
    source = SimpleNamespace(ref=None, scope=None, validate_config=lambda _: None)
    frozen = native._OpenedPanel(source, panel, instruments)

    def mutable_access():
        pytest.fail('frozen derivation must not read custom signals')

    monkeypatch.setattr(pipeline, '_get_custom_signal_exprs', mutable_access)
    fields = {'ma10', 'kdj_j', 'consecutive_limit_ups'}
    result = frozen.read_panel(None, ['600000.SH'], days[10], days[-1], fields)
    assert result.select(sorted(fields)).equals(expected.tail(3).select(sorted(fields)))
    assert result['consecutive_limit_ups'].to_list() == [2, 3, 0]
    assert frozen.read_panel(None, ['600000.SH'], days[10], days[10], fields).equals(result.head(1))
    with pytest.raises(BacktestJobError) as error:
        frozen.read_panel(None, ['600000.SH'], days[10], days[-1], {'turnover_rate'})
    assert error.value.missing == ('turnover_rate',)
    with pytest.raises(BacktestJobError) as error:
        native._OpenedPanel(source, panel, instruments.drop('listing_date')).read_panel(
            None, ['600000.SH'], days[10], days[-1], fields)
    assert error.value.missing == ('listing_date',)


def test_first_limit_up_baseline_only_freezes_one_config(tmp_path, monkeypatch):
    seed = Path(native.__file__).resolve().parents[1] / 'strategy' / 'seeds' / 'first_limit_up.py'
    strategy_file = tmp_path / seed.name
    strategy_file.write_bytes(seed.read_bytes())
    strategy_engine = StrategyEngine([tmp_path])
    adapter = native.NativeResearchAdapters(tmp_path, strategy_engine, None)
    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(64)]
    panel = make_panel(days, [10.] * len(days))
    source = SimpleNamespace(scope=SimpleNamespace(start=days[0], end=days[-1]),
                             as_of=datetime.combine(days[-1] + timedelta(days=1), datetime.min.time(), tzinfo=CN_TZ),
                             read_panel=lambda *_: panel)
    inputs = native.ResearchInputs(strategy_id='first_limit_up', start=days[60], end=days[-1],
                                  symbols=['600000.SH'], snapshot_ref={'job_id': 'a' * 64, 'node_id': 'prices',
                                                                      'snapshot_id': 'b' * 64})
    monkeypatch.setattr(native, '_instrument_rows', lambda *_: [{'symbol': '600000.SH', 'name': '普通股票',
                                                               'listing_date': '2000-01-01'}])
    payload = adapter._capture({**inputs.model_dump(exclude_none=True), 'candidates': []}, inputs, source, None)
    assert len(payload['configs']) == 1
    assert (payload['search']['method'], payload['search']['trials']) == ('explicit', 0)
    budget = EvaluationBudget(payload['search']['trials'], 1, 1, 0, 3, 14)
    assert (budget.candidates, budget.total_calls) == (0, 4)
    with pytest.raises(ValueError, match='非空列表'):
        strategy_search_plan({'candidates': []}, {'parameters': {'gate': {'optimizable': True}}})
    with pytest.raises(ValueError, match='参数覆盖'):
        strategy_search_plan({'candidates': [{}]}, {'parameters': {}})
