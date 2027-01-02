import json
from dataclasses import asdict
from datetime import date, timedelta
from threading import Event

import polars as pl
import pytest

from app.api import backtest_jobs
from app.backtest import signal_assessment
from app.backtest.performance_plans import prepare_local_strategy_plans
from app.services.backtest_job_store import BacktestJobStore
from app.services.local_performance_baseline import build_local_baseline
from app.services.performance_catalog import PerformanceCatalog, collect_signals
from app.services.performance_queue import (
    PerformanceQueue,
    ResearchConflictError,
    dependency_digest,
)
from app.services.performance_signals import SignalJobs, run_signal_job
from app.strategy import custom_signals
from app.strategy.strict_signal_data import MARKET_INDEX


def test_existing_data_research_pipeline(tmp_path, monkeypatch):
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(120)]
    for i, day in enumerate(days):
        path = tmp_path / 'kline_daily_enriched' / f'date={day}' / 'part.parquet'
        path.parent.mkdir(parents=True)
        close = 12. if i % 3 == 1 else 10.
        pl.DataFrame({'symbol': ['600001.SH', '600002.SH'], 'date': [day, day],
                      'open': [10., 10.], 'high': [12., 10.], 'low': [10., 10.], 'close': [close, 10.],
                      'turnover_rate': [9. if i % 3 == 1 else 1., 1.], 'volume': [100., 100.], 'amount': [900. if i % 7 == 1 else 100., 100.]}).write_parquet(path)
    (tmp_path / 'trading_calendar.json').write_text(json.dumps([d.isoformat() for d in days]))
    baseline = build_local_baseline(tmp_path)
    assert baseline and baseline.local and baseline.snapshot()[0].startswith('local:')
    for name in ('alpha', 'beta'):
        custom_signals.save_one(tmp_path, {'id': name, 'name': name, 'kind': 'both',
                                'conditions': [{'left': 'turnover_rate', 'op': '>', 'right': 3}]})
    monkeypatch.setattr(backtest_jobs.settings, 'data_dir', tmp_path)
    store = BacktestJobStore(tmp_path)
    signals = SignalJobs(store)
    assert signals.reconcile(collect_signals(tmp_path), baseline) == 2
    for _ in range(2):
        backtest_jobs._run_job(store.next_queued(), store)
    rows = PerformanceCatalog(store).list_current()
    assert all(r['research_only'] and r['assessment_status'] == 'ok' for r in rows), rows
    scan, = signals.confirm([int(rows[0]['version'])], baseline)
    backtest_jobs._run_job(store.next_queued(), store)
    assert store.get(scan['job_id'])['state'] == 'succeeded', store.get(scan['job_id'])
    ids = prepare_local_strategy_plans(store, baseline)
    assert len(ids) == 3 and prepare_local_strategy_plans(store, baseline) == ids
    queue = PerformanceQueue(store)
    with pytest.raises(ResearchConflictError, match="单信号对照"):
        queue.confirm([ids[-1]])
    jobs = queue.confirm(ids)
    for job in jobs:
        backtest_jobs._run_job(store.next_queued(), store)
        saved = store.get(job['job_id'])
        assert saved['state'] == 'succeeded', saved.get('error')
        assert store.read_result(job['job_id'])['stats']['full_kind'] == 'candidate_execution'
    assert len(queue.candidates()) == 3
    assert all(row['state'] == 'research_only' for row in queue.candidates())
    with pytest.raises(ResearchConflictError, match='不能批准入库'):
        queue.approve(ids[-1], 'test', data_dir=tmp_path, engine=None)


@pytest.mark.parametrize('local', [True, False])
def test_signal_assessment_uses_locked_calendar_only_for_local_research(tmp_path, monkeypatch, local):
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(4)]
    facts = tmp_path / 'facts.parquet'
    pl.DataFrame({'symbol': ['A'] * 3, 'date': [days[0], days[2], days[3]],
                  'close': [11., 12., 13.]}).write_parquet(facts)
    # Only days 0–2 are frozen. Day 1 has no bar; day 3 must stay unknown.
    locked = {'local': local, 'facts': facts.name, 'dependencies': {facts.name: dependency_digest(facts)},
              'calendar': [d.isoformat() for d in days[:3]],
              'assessment': {'train_start': days[0].isoformat(),
                             'validation_segments': [[days[1].isoformat(), days[2].isoformat()]],
                             'rules': asdict(signal_assessment.SignalAssessmentRules(1, 1, .5, 1))}}
    config = {'baseline': locked, 'signal': {'id': 'strict_example', 'name': 'test', 'kind': 'both',
              'conditions': [{'left': 'close', 'op': '>', 'right': 10}],
              'data_contract': {'version': 1, 'inputs': {'close': 1}, 'ohlc_window': 0}}}

    def assess(panel, calendar, **kwargs):
        assert calendar == days[:3]
        assert panel[MARKET_INDEX].to_list() == [0, 2, None]
        assert panel['signal'].to_list() == [True, True, None]
        return {'status': 'ok'}

    monkeypatch.setattr(signal_assessment, 'assess_signal', assess)
    result = run_signal_job('signal_assessment', config, tmp_path, lambda _: None, Event())
    assert result['status'] == ('ok' if local else 'insufficient_data')


def test_local_signal_features_materialize_registered_factors():
    """注册表已知、依赖闭合到基准列的因子都应补算; base 列仍须基准自带。"""
    from app.services.performance_signals import local_signal_features

    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(60)]
    panel = pl.DataFrame({'symbol': ['A'] * 60, 'date': days,
                          'open': [10.] * 60, 'high': [11.] * 60, 'low': [9.] * 60,
                          'close': [10.] * 59 + [20.], 'volume': [100.] * 60,
                          'amount': [100.] * 59 + [300.]})
    signals = [
        {'id': 'builtin_amount', 'conditions': [{'left': 'amount_ratio_5d', 'op': '>', 'right': 1}]},
        {'id': 'builtin_high', 'conditions': [{'left': 'distance_to_high_60d', 'op': '>', 'right': -0.1}]},
        {'id': 'virtual_boll', 'conditions': [{'left': 'boll_width', 'op': '<', 'right': .5}]},
        {'id': 'virtual_bias', 'conditions': [{'left': 'ma20_bias', 'op': '>', 'right': 0}]},
        {'id': 'strict_limit', 'conditions': [{'left': 'strict_close_limit', 'op': '==', 'right': 1}]},
    ]
    actual = local_signal_features(panel, signals, trading_dates=days)
    assert actual['amount_ratio_5d'][:5].null_count() == 5
    assert actual['amount_ratio_5d'][-1] == pytest.approx(2.0)
    assert actual['distance_to_high_60d'][-1] == pytest.approx(0.0)
    assert actual['boll_width'][-1] is not None
    assert actual['ma20_bias'][-1] == pytest.approx(20 / ((19 * 10 + 20) / 20) - 1)
    # base 列 (严格封板事实) 不能凭空造出来, 仍交给评估器判定数据不足。
    assert 'strict_close_limit' not in actual.columns
    assert local_signal_features(panel, signals).columns == panel.columns


def test_local_signal_warmup_adds_history_boundary_rows(tmp_path):
    """评估窗口之前的历史只用于指标预热, 不进入评估日历。"""
    from app.services.performance_signals import (
        extend_panel_with_history, local_signal_features,
    )

    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(90)]
    for i, day in enumerate(days):
        path = tmp_path / 'kline_daily_enriched' / f'date={day}' / 'part.parquet'
        path.parent.mkdir(parents=True)
        pl.DataFrame({'symbol': ['A'], 'date': [day], 'open': [10.], 'high': [11. + i / 100],
                      'low': [9.], 'close': [10. + i / 100], 'volume': [100.], 'amount': [100.]}).write_parquet(path)
    calendar = days[-10:]
    panel = pl.DataFrame({'symbol': ['A'] * 10, 'date': calendar,
                          'open': [10.] * 10, 'high': [11.] * 10, 'low': [9.] * 10,
                          'close': [10.] * 10, 'volume': [100.] * 10, 'amount': [100.] * 10,
                          'eligible': [True] * 10, 'entry_open': [10.] * 10, 'closing_value': [10.] * 10})
    signal = {'id': 'high60', 'conditions': [{'left': 'distance_to_high_60d', 'op': '>', 'right': -1}]}
    extended = extend_panel_with_history(panel, tmp_path, calendar, [signal])
    assert extended.height > panel.height
    assert extended['date'].min() < calendar[0]
    featured = local_signal_features(extended, [signal], trading_dates=calendar)
    assert featured.filter(pl.col('date') == calendar[0])['distance_to_high_60d'][0] is not None


def test_previous_signal_carries_the_bar_before_the_window(tmp_path):
    """窗口首日的触发边沿要参考窗口前最后一根: 已成立的持续信号不是新触发。"""
    from app.services.performance_signals import attach_previous_signal

    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(6)]
    panel = pl.DataFrame({'symbol': ['A'] * 6, 'date': days, 'close': [10.] * 6})
    calendar = days[2:]
    # 窗口前最后一根收盘 20, 窗口内 10: 条件 close < 15 在窗口前是假, 窗口首日为真。
    panel = panel.with_columns(
        pl.when(pl.col('date') < calendar[0]).then(20.0).otherwise(10.0).alias('close'),
    )
    expr = pl.col('close') < 15
    carried = attach_previous_signal(panel, expr, calendar[0])
    assert carried['signal_prev'].to_list() == [False] * 6
    # 没有窗口外历史时保持原样, 不凭空造 signal_prev。
    assert 'signal_prev' not in attach_previous_signal(panel.filter(pl.col('date') >= calendar[0]),
                                                       expr, calendar[0]).columns




def test_local_signal_features_materializes_higher_timeframe_factors():
    """引用 uf_mtf_* 的信号要先重采样周/月线并补足历史, 否则信号表达式缺列。"""
    from app.factors.registry import unregister_factor
    from app.factors.store import register_definition
    from app.services.performance_signals import (
        attach_previous_signal,
        local_feature_warmup,
        local_signal_features,
    )
    from app.services.timeframe_data import MTF_DAILY_HISTORY_BARS

    fid = 'uf_mtf_test_trend'
    definition = {
        'id': fid, 'label': '测试跨周期周线多头', 'kind': 'custom', 'lang': 'python',
        'status': 'active', 'version': 1,
        'formula': (
            'w_ma5 = ctx.col("w_ma5")\n'
            'w_ma20 = ctx.col("w_ma20")\n'
            'w_ma20_up = ctx.col("w_ma20_up")\n'
            'trend = (w_ma5 > w_ma20) & w_ma20_up\n'
            'pl.when(trend.fill_null(False)).then(1.0).otherwise(0.0)'
        ),
    }
    register_definition(definition)
    try:
        days = []
        cursor = date(2024, 1, 1)
        while len(days) < 160:
            if cursor.weekday() < 5:
                days.append(cursor)
            cursor += timedelta(days=1)
        closes = [10. + i * 0.05 for i in range(len(days))]
        panel = pl.DataFrame({
            'symbol': ['A'] * len(days), 'date': days,
            'open': closes, 'high': [c * 1.01 for c in closes],
            'low': [c * 0.99 for c in closes], 'close': closes,
            'volume': [100.] * len(days), 'amount': [100. * c for c in closes],
        })
        signal = {'id': 'mtf_test', 'name': 'mtf', 'kind': 'entry',
                  'conditions': [{'left': fid, 'op': '>=', 'right': 1}]}
        assert local_feature_warmup({fid}) >= MTF_DAILY_HISTORY_BARS

        featured = local_signal_features(panel, [signal], trading_dates=days)
        assert fid in featured.columns
        assert featured[fid][-1] == pytest.approx(1.0)

        carried = attach_previous_signal(featured, pl.col(fid) >= 1, days[140])
        assert 'signal_prev' in carried.columns
    finally:
        unregister_factor(fid)
