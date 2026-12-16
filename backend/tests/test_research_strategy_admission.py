from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import HTTPException

from app.api.research_tasks import invoke
from app.backtest.matrix import build_basic_filter_mask, build_market_data_matrix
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
    source = SimpleNamespace(scope=SimpleNamespace(evaluation_start=None, first_evaluation_day=days[0], start=days[0]), read_panel=lambda *_, **__: panel)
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
    assert '3 根预热日线' in error.value.detail['message']
    assert '只有 2 根' in error.value.detail['message']


def test_snapshot_without_warmup_names_the_missing_preheat_option():
    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(5)]
    panel = make_panel(days, [10.] * 5)
    message = native._universe_gap(panel, days[3], days[4], 10, 'demo_strategy', has_warmup=False)
    assert 'demo_strategy' in message
    assert '至少 10 根预热日线' in message
    assert '最多只有 3 根' in message
    assert '用于策略研究' in message
    strategy = SimpleNamespace(matrix_strategy=SimpleNamespace(required_warmup_bars=lambda p: p['lookback']))
    with pytest.raises(HTTPException) as error:
        invoke(native._require_warmup, strategy,
               SimpleNamespace(params={'lookback': 3}, start=days[4]), 2, has_warmup=False)
    assert '用于策略研究' in error.value.detail['message']
    assert error.value.detail['missing'] == ['warmup']


def test_long_strategy_prefix_does_not_consume_formal_span():
    start, end = date(2026, 5, 22), date(2026, 11, 20)
    scope_start = start - timedelta(days=900)
    days = [start - timedelta(days=i) for i in range(1, 731) if (start - timedelta(days=i)).weekday() < 5]
    panel = make_panel([*sorted(days[-262:]), start, end], [10.] * 264)
    calls = []

    def read(_repo, _symbols, lower, upper, _fields, **__):
        calls.append((lower, upper))
        return panel.filter(pl.col('date').is_between(lower, upper))

    source = SimpleNamespace(scope=SimpleNamespace(start=scope_start, first_evaluation_day=scope_start, evaluation_start=None, end=end), read_panel=read,
                             as_of=datetime(2026, 11, 21, tzinfo=CN_TZ))
    inputs = SimpleNamespace(start=start, first_evaluation_day=start, evaluation_start=None, end=end, symbols=['600000.SH'])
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


def test_frozen_historical_shares_are_pit_and_reach_matrix():
    days = [date(2025, 1, 2), date(2025, 1, 3), date(2025, 1, 6), date(2025, 1, 7)]
    panel = make_panel(days, [10.] * len(days))
    history = pl.DataFrame({
        'symbol': ['600000.SH', '600000.SH'],
        'period_end': [date(2024, 6, 30), date(2024, 12, 31)],
        'announce_date': [date(2025, 1, 3), date(2025, 1, 6)],
        'total_shares': [100., 200.], 'float_shares': [80., 160.],
        'source_url': ['tdx://archive', 'tdx://archive'], 'source_sha256': ['a' * 64, 'b' * 64],
        'source_md5': ['c' * 32, 'd' * 32], 'catalog_sha256': ['e' * 64, 'e' * 64],
        'source_share_unit': ['shares', 'shares'],
    })
    repo = SimpleNamespace(get_historical_shares=lambda: history)
    evidence = native._freeze_share_history(
        repo, ['600000.SH'], {'total_shares', 'float_shares'}, panel, days[2], days[-1],
    )
    assert evidence['sha256'] == native.json_digest(evidence['records'])
    frozen_panel = native._apply_frozen_share_history(panel, evidence['records'])
    assert frozen_panel['total_shares'].to_list() == [None, None, 100., 200.]
    assert frozen_panel['float_shares'].to_list() == [None, None, 80., 160.]

    instruments = pl.DataFrame({'symbol': ['600000.SH'], 'total_shares': [999.], 'float_shares': [999.]})
    source = SimpleNamespace(ref=None, scope=None, validate_config=lambda _: None)
    opened = native._OpenedPanel(source, frozen_panel, instruments)
    returned = opened.read_panel(None, ['600000.SH'], days[2], days[-1], {'total_shares', 'float_shares'})
    market = build_market_data_matrix(returned, field_columns={'total_shares', 'float_shares'})
    assert market.field('total_shares').tolist() == [[100.], [200.]]
    assert market.field('float_shares').tolist() == [[80.], [160.]]
    assert build_basic_filter_mask(market, {'market_cap_min': 1500.}).ravel().tolist() == [False, True]


def test_historical_share_admission_rejects_conflicts_and_gaps():
    days = [date(2025, 1, 2), date(2025, 1, 3)]
    panel = make_panel(days, [10.] * len(days))
    repo = SimpleNamespace(get_historical_shares=lambda: pl.DataFrame({
        'symbol': ['600000.SH'], 'period_end': [date(2024, 6, 30)],
        'announce_date': [date(2025, 1, 2)], 'total_shares': [100.], 'float_shares': [80.],
    }))
    with pytest.raises(BacktestJobError) as error:
        native._freeze_share_history(repo, ['600000.SH'], {'total_shares'}, panel, days[0], days[-1])
    assert error.value.missing == ('historical_total_shares',)

    conflict = pl.concat([repo.get_historical_shares(), pl.DataFrame({
        'symbol': ['600000.SH'], 'period_end': [date(2024, 9, 30)],
        'announce_date': [date(2025, 1, 2)], 'total_shares': [110.], 'float_shares': [80.],
    })])
    repo.get_historical_shares = lambda: conflict
    evidence = native._freeze_share_history(
        repo, ['600000.SH'], {'total_shares'}, panel, days[1], days[-1],
    )
    # 同日披露多个报告期时取最新期口径，而不是判定冲突。
    assert [(row['period_end'], row['total_shares']) for row in evidence['records']] == [('2024-09-30', 110.)]

    duplicated = pl.concat([conflict, pl.DataFrame({
        'symbol': ['600000.SH'], 'period_end': [date(2024, 9, 30)],
        'announce_date': [date(2025, 1, 2)], 'total_shares': [120.], 'float_shares': [80.],
    })])
    repo.get_historical_shares = lambda: duplicated
    with pytest.raises(BacktestJobError) as error:
        native._freeze_share_history(repo, ['600000.SH'], {'total_shares'}, panel, days[1], days[-1])
    assert error.value.missing == ('historical_total_shares',)


def test_first_limit_up_baseline_only_freezes_one_config(tmp_path, monkeypatch):
    seed = Path(native.__file__).resolve().parents[1] / 'strategy' / 'seeds' / 'first_limit_up.py'
    strategy_file = tmp_path / seed.name
    strategy_file.write_bytes(seed.read_bytes())
    strategy_engine = StrategyEngine([tmp_path])
    adapter = native.NativeResearchAdapters(tmp_path, strategy_engine, SimpleNamespace(
        get_historical_shares=lambda: pl.DataFrame({
            'symbol': ['600000.SH'], 'period_end': [date(2024, 12, 31)],
            'announce_date': [date(2024, 12, 31)], 'total_shares': [100.], 'float_shares': [80.],
        }),
    ))
    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(64)]
    panel = make_panel(days, [10.] * len(days))
    source = SimpleNamespace(scope=SimpleNamespace(evaluation_start=None, first_evaluation_day=days[0], start=days[0], end=days[-1]),
                             as_of=datetime.combine(days[-1] + timedelta(days=1), datetime.min.time(), tzinfo=CN_TZ),
                             read_panel=lambda *_, **__: panel)
    inputs = native.ResearchInputs(strategy_id='first_limit_up', start=days[60], end=days[-1],
                                  symbols=['600000.SH'], snapshot_ref={'job_id': 'a' * 64, 'node_id': 'prices',
                                                                      'snapshot_id': 'b' * 64})
    monkeypatch.setattr(native, '_instrument_rows', lambda *_: [{'symbol': '600000.SH', 'name': '普通股票',
                                                               'listing_date': '2000-01-01'}])
    payload = adapter._capture({**inputs.model_dump(exclude_none=True), 'candidates': [], 'objective': 'return'}, inputs, source, None)
    assert len(payload['configs']) == 1
    assert payload['share_history']['records'][0]['total_shares'] == 100.
    assert payload['share_history']['sha256'] == native.json_digest(payload['share_history']['records'])
    assert (payload['search']['method'], payload['search']['trials']) == ('explicit', 0)
    budget = EvaluationBudget(payload['search']['trials'], 1, 1, 0, 3, 14)
    assert (budget.candidates, budget.total_calls) == (0, 4)
    with pytest.raises(ValueError, match='非空列表'):
        strategy_search_plan({'candidates': []}, {'parameters': {'gate': {'optimizable': True}}})
    with pytest.raises(ValueError, match='参数覆盖'):
        strategy_search_plan({'candidates': [{}]}, {'parameters': {}})


def test_research_snapshot_uses_1000_bars_per_symbol_at_a_later_start():
    days = [date(2020, 1, 1) + timedelta(days=i) for i in range(1400)]
    start = days[-1]
    first = make_panel(days, [10.] * len(days))
    second = make_panel([*days[::2], start], [10.] * 701, '600001.SH')
    scope = SimpleNamespace(start=days[0], end=start, evaluation_start=days[-90])
    source = SimpleNamespace(scope=scope, read_panel=lambda *_, **__: pl.concat([first, second]))
    inputs = SimpleNamespace(start=start, end=start, symbols=['600000.SH', '600001.SH'])
    panel = native._strategy_panel(source, inputs)
    assert panel.filter(pl.col('date') < start).group_by('symbol').len().sort('symbol')['len'].to_list() == [1000, 700]
    assert panel.filter(pl.col('date') == start).height == 2
    assert native._available_warmup(panel, inputs) == 700

