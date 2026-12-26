from dataclasses import asdict
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest


@pytest.fixture(autouse=True)
def _local_strategy_backtest_default(monkeypatch):
    """历史用例假定本机策略回测开启；远程派发用例在测试内显式关闭。"""
    from app.services import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_strategy_enabled", lambda: True)
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import backtest_jobs, performance_research
from app.backtest.signal_assessment import SignalAssessmentRules
from app.services.backtest_job_store import BacktestJobStore
from app.services.performance_catalog import PerformanceCatalog, collect_signals
from app.services.performance_queue import ResearchConflictError, dependency_digest
from app.services.performance_signals import FrozenSignalBaseline, SignalJobs
from app.services.performance_strategy_jobs import PerformanceStrategyJobs
from app.strategy import custom_signals


def _baseline(tmp_path) -> FrozenSignalBaseline:
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(52)]
    bars = pl.DataFrame([
        {'symbol': symbol, 'date': day, 'eligible': True, 'entry_open': 10.,
         'rsi_14': (90. if index % 5 == 1 else 10.) if symbol == 'A' else 20.,
         'closing_value': 12. if symbol == 'A' and index % 5 == 4 else 10.}
        for symbol in ('A', 'B') for index, day in enumerate(days)
    ])
    path = tmp_path / 'facts.parquet'
    bars.write_parquet(path)
    rule = asdict(SignalAssessmentRules(1, 1, .9, 1))

    def phase(start: int, validation: int, end: int) -> dict:
        return {'train_start': days[start].isoformat(),
                'validation_segments': [[days[validation].isoformat(), days[end].isoformat()]],
                'rules': rule}

    return FrozenSignalBaseline(
        path.name, dependency_digest(path), '隔离测试事实', tuple(day.isoformat() for day in days),
        phase(0, 12, 24),
        {**phase(25, 38, 51), 'limits': {'max_thresholds': 1, 'max_pairs': 0, 'max_review': 2}},
    )


def _signal(**overrides) -> dict:
    return {'id': 'sample', 'name': '样本', 'kind': 'both',
            'conditions': [{'left': 'rsi_14', 'op': '>', 'right': 30}], **overrides}


def _client(store: BacktestJobStore, tmp_path, baseline):
    app = FastAPI()
    app.state.verified_signal_baseline = baseline
    app.state.strategy_engine = SimpleNamespace(strategy_definitions=lambda: [])
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path),
                                     earliest_daily_date=lambda: date(2024, 1, 1),
                                     latest_daily_date=lambda: date(2024, 2, 20))
    app.include_router(performance_research.router)
    app.dependency_overrides[performance_research.require_management] = lambda: None
    return TestClient(app)


def test_manual_signal_assessment_keeps_history_and_allows_rerun(tmp_path, monkeypatch):
    baseline = _baseline(tmp_path)
    custom_signals.save_one(tmp_path, _signal())
    store = BacktestJobStore(tmp_path)
    monkeypatch.setattr(backtest_jobs.settings, 'data_dir', tmp_path)
    jobs = SignalJobs(store)
    entry = next(item for item in collect_signals(tmp_path) if item[1] == 'sample')

    first = jobs.assess(entry, baseline)
    assert first['reused'] is False and first['status'] == 'queued'
    current = next(row for row in PerformanceCatalog(store).list_current() if row['id'] == 'sample')
    assert current['assessment_job_id'] == first['job_id']
    assert current['assessment_status'] == 'queued'

    # 同一版本仍在排队时重复点击复用同一任务，避免队列里堆叠。
    assert jobs.assess(entry, baseline) == {'job_id': first['job_id'], 'status': 'queued', 'reused': True}

    backtest_jobs._run_job(store.get(first['job_id']), store)
    assert store.get(first['job_id'])['state'] == 'succeeded'

    second = jobs.assess(entry, baseline)
    assert second['reused'] is False and second['job_id'] != first['job_id']
    current = next(row for row in PerformanceCatalog(store).list_current() if row['id'] == 'sample')
    assert current['assessment_job_id'] == second['job_id']
    # 旧报告仍可按任务 id 读取，未被覆盖。
    assert store.get(first['job_id'])['state'] == 'succeeded'


def test_manual_signal_assessment_rejects_minute_signal(tmp_path):
    baseline = _baseline(tmp_path)
    custom_signals.save_one(tmp_path, _signal(id='minute', timeframe='intraday'))
    jobs = SignalJobs(BacktestJobStore(tmp_path))
    entry = next(item for item in collect_signals(tmp_path) if item[1] == 'minute')
    with pytest.raises(ResearchConflictError, match='分钟信号'):
        jobs.assess(entry, baseline)


def test_manual_strategy_assessment_keeps_history_and_allows_rerun(tmp_path, monkeypatch):
    store = BacktestJobStore(tmp_path)
    PerformanceCatalog(store).reconcile(
        [('strategy', 'demo', 'Demo', True, {'source': 'v1', 'meta': {}, 'overrides': {}, 'signals': {}})],
        kind='strategy',
    )
    monkeypatch.setattr('app.backtest.worker.encode_backtest_config', lambda config: {
        'strategy_id': config.strategy_id, 'start': config.start.isoformat(),
        'end': config.end.isoformat(), 'mode': config.mode, 'matching': config.matching,
        'symbols': config.symbols,
    })
    jobs = PerformanceStrategyJobs(store)
    kwargs = {'earliest': date(2020, 1, 1), 'latest': date(2025, 12, 31), 'data_revisions': {'daily': 'rev-1'}}

    first = jobs.assess('demo', **kwargs)
    assert first['reused'] is False and first['status'] == 'queued'
    current = PerformanceCatalog(store).list_current()[0]
    assert current['assessment_job_id'] == first['job_id']
    assert jobs.assess('demo', **kwargs) == {'job_id': first['job_id'], 'status': 'queued', 'reused': True}

    with store.connection() as db:
        db.execute("UPDATE jobs SET state='succeeded', metrics='{}' WHERE id=?", (first['job_id'],))
        db.commit()

    second = jobs.assess('demo', **kwargs)
    assert second['reused'] is False and second['job_id'] != first['job_id']
    assert PerformanceCatalog(store).list_current()[0]['assessment_job_id'] == second['job_id']
    assert store.get(first['job_id'])['state'] == 'succeeded'


def test_assess_endpoint_requires_available_baseline(tmp_path, monkeypatch):
    store = BacktestJobStore(tmp_path)
    custom_signals.save_one(tmp_path, _signal())
    monkeypatch.setattr(performance_research, 'get_store', lambda: store)
    monkeypatch.setattr(performance_research, 'admit_request', lambda *args: None)
    client = _client(store, tmp_path, None)

    response = client.post('/api/performance-research/assess', json={'kind': 'signal', 'object_id': 'sample'})
    assert response.status_code == 409 and '缺少可用基准' in response.json()['detail']


def test_assess_endpoint_creates_signal_job(tmp_path, monkeypatch):
    baseline = _baseline(tmp_path)
    custom_signals.save_one(tmp_path, _signal())
    store = BacktestJobStore(tmp_path)
    monkeypatch.setattr(performance_research, 'get_store', lambda: store)
    monkeypatch.setattr(performance_research, 'admit_request', lambda *args: None)
    client = _client(store, tmp_path, baseline)

    response = client.post('/api/performance-research/assess', json={'kind': 'signal', 'object_id': 'sample'})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body['status'] == 'queued' and body['reused'] is False
    assert store.get(body['job_id'])['kind'] == 'signal_assessment'
    assert client.post('/api/performance-research/assess', json={'kind': 'signal', 'object_id': 'missing'}).status_code == 404
    assert client.post('/api/performance-research/assess', json={'kind': 'signal'}).status_code == 422
