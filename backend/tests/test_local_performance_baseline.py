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
    assert all(r['research_only'] and r['assessment_status'] == 'passed' for r in rows), rows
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
                             'rules': asdict(signal_assessment.SignalAssessmentRules(1, 1, .5, 0, .5, 1, 1))}}
    config = {'baseline': locked, 'signal': {'id': 'strict_example', 'name': 'test', 'kind': 'both',
              'conditions': [{'left': 'close', 'op': '>', 'right': 10}],
              'data_contract': {'version': 1, 'inputs': {'close': 1}, 'ohlc_window': 0}}}

    def assess(panel, calendar, **kwargs):
        assert calendar == days[:3]
        assert panel[MARKET_INDEX].to_list() == [0, 2, None]
        assert panel['signal'].to_list() == [True, True, None]
        return {'status': 'passed'}

    monkeypatch.setattr(signal_assessment, 'assess_signal', assess)
    result = run_signal_job('signal_assessment', config, tmp_path, lambda _: None, Event())
    assert result['status'] == ('passed' if local else 'insufficient_data')


def test_local_signal_features_materialize_approved_builtin_inputs_only():
    from app.services.performance_signals import local_signal_features

    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(60)]
    panel = pl.DataFrame({'symbol': ['A'] * 60, 'date': days,
                          'close': [10.] * 59 + [20.], 'amount': [100.] * 59 + [300.]})
    signals = [
        {'id': 'builtin_amount', 'conditions': [{'left': 'amount_ratio_5d', 'op': '>', 'right': 1}]},
        {'id': 'builtin_high', 'conditions': [{'left': 'distance_to_high_60d', 'op': '>', 'right': -0.1}]},
        {'id': 'strict_limit', 'conditions': [{'left': 'strict_close_limit', 'op': '==', 'right': 1}]},
    ]
    actual = local_signal_features(panel, signals, trading_dates=days)
    assert actual['amount_ratio_5d'][:5].null_count() == 5
    assert actual['amount_ratio_5d'][-1] == pytest.approx(2.0)
    assert actual['distance_to_high_60d'][-1] == pytest.approx(0.0)
    assert 'strict_close_limit' not in actual.columns
    assert local_signal_features(panel, signals).columns == panel.columns
