from dataclasses import asdict
from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import backtest_jobs, performance_research
from app.backtest.signal_assessment import SignalAssessmentRules
from app.services.backtest_job_store import BacktestJobStore
from app.services.performance_queue import dependency_digest
from app.services.performance_signals import FrozenSignalBaseline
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


def test_batch_assess_submits_signals_and_reports_skips(tmp_path, monkeypatch):
    baseline = _baseline(tmp_path)
    custom_signals.save_one(tmp_path, _signal(id='sample', name='样本一'))
    custom_signals.save_one(tmp_path, _signal(id='sample2', name='样本二'))
    custom_signals.save_one(tmp_path, _signal(id='minute', name='分钟', timeframe='intraday'))
    store = BacktestJobStore(tmp_path)
    monkeypatch.setattr(performance_research, 'get_store', lambda: store)
    monkeypatch.setattr(performance_research, 'admit_request', lambda *args: None)
    client = _client(store, tmp_path, baseline)

    response = client.post('/api/performance-research/assess-batch', json={
        'kind': 'signal', 'object_ids': ['sample', 'sample2', 'minute', 'missing', 'sample'],
    })
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body['submitted'], body['reused'], body['failed']) == (2, 0, 2)
    errors = {item['object_id']: item.get('error') for item in body['results'] if item.get('error')}
    assert '分钟信号' in errors['minute']
    assert '找不到该对象' in errors['missing']
    # 重复的 object_id 只处理一次。
    assert len(body['results']) == 4
    for item in body['results']:
        if item['object_id'] in {'sample', 'sample2'}:
            assert item['status'] == 'queued' and item['reused'] is False
            assert store.get(item['job_id'])['kind'] == 'signal_assessment'

    # 同一批再次提交时，仍在排队的任务被复用，不会堆叠。
    again = client.post('/api/performance-research/assess-batch', json={
        'kind': 'signal', 'object_ids': ['sample', 'sample2'],
    }).json()
    assert (again['submitted'], again['reused'], again['failed']) == (0, 2, 0)


def test_batch_assess_validates_body(tmp_path, monkeypatch):
    baseline = _baseline(tmp_path)
    store = BacktestJobStore(tmp_path)
    monkeypatch.setattr(performance_research, 'get_store', lambda: store)
    monkeypatch.setattr(performance_research, 'admit_request', lambda *args: None)
    client = _client(store, tmp_path, baseline)

    url = '/api/performance-research/assess-batch'
    assert client.post(url, json={'kind': 'signal', 'object_ids': []}).status_code == 422
    assert client.post(url, json={'kind': 'signal', 'object_ids': ['x'] * 1001}).status_code == 422
    assert client.post(url, json={'kind': 'candidate', 'object_ids': ['x']}).status_code == 422
    assert client.post(url, json={'kind': 'signal'}).status_code == 422


def test_batch_assess_requires_available_baseline(tmp_path, monkeypatch):
    store = BacktestJobStore(tmp_path)
    custom_signals.save_one(tmp_path, _signal())
    monkeypatch.setattr(performance_research, 'get_store', lambda: store)
    monkeypatch.setattr(performance_research, 'admit_request', lambda *args: None)
    client = _client(store, tmp_path, None)

    response = client.post('/api/performance-research/assess-batch', json={
        'kind': 'signal', 'object_ids': ['sample'],
    })
    assert response.status_code == 409 and '缺少可用基准' in response.json()['detail']


def test_batch_assess_submits_strategy_jobs(tmp_path, monkeypatch):
    baseline = _baseline(tmp_path)
    store = BacktestJobStore(tmp_path)
    entries = [
        ('strategy', 'demo', 'Demo', True, {'source': 'v1', 'meta': {}, 'overrides': {}, 'signals': {}}),
        ('strategy', 'demo2', 'Demo2', True, {'source': 'v1', 'meta': {}, 'overrides': {}, 'signals': {}}),
    ]
    monkeypatch.setattr(performance_research, 'get_store', lambda: store)
    monkeypatch.setattr(performance_research, 'admit_request', lambda *args: None)
    monkeypatch.setattr(performance_research, 'collect_objects', lambda *args, **kwargs: iter(entries))
    monkeypatch.setattr('app.api.backtest._daily_data_revisions', lambda: {'daily': 'rev-1'})
    monkeypatch.setattr(backtest_jobs, '_daily_data_revisions', lambda: {'daily': 'rev-1'})
    monkeypatch.setattr('app.backtest.worker.encode_backtest_config', lambda config: {
        'strategy_id': config.strategy_id, 'start': config.start.isoformat(),
        'end': config.end.isoformat(), 'mode': config.mode, 'matching': config.matching,
        'symbols': config.symbols,
    })
    client = _client(store, tmp_path, baseline)

    body = client.post('/api/performance-research/assess-batch', json={
        'kind': 'strategy', 'object_ids': ['demo', 'demo2', 'missing'],
    }).json()
    assert (body['submitted'], body['reused'], body['failed']) == (2, 0, 1)
    for item in body['results']:
        if item['object_id'] == 'missing':
            assert item['error'] == '找不到该对象'
            continue
        job = store.get(item['job_id'])
        assert job['kind'] == 'strategy' and job['state'] == 'queued'
