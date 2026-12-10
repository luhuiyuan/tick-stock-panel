from dataclasses import asdict, replace
from datetime import date, timedelta

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import backtest_jobs, performance_research
from app.backtest.signal_assessment import SignalAssessmentRules
from app.services.backtest_job_store import BacktestJobStore
from app.services.performance_catalog import PerformanceCatalog, collect_signals
from app.services.performance_queue import ResearchConflictError, dependency_digest
from app.services.performance_signals import FrozenSignalBaseline, SignalJobs
from app.strategy import custom_signals


def test_signal_assessment_and_scan_use_existing_worker_and_keep_old_evidence(tmp_path, monkeypatch):
    days = [date(2024, 1, 1) + timedelta(days=i) for i in range(52)]
    bars = pl.DataFrame([
        {'symbol': s, 'date': day, 'eligible': True, 'entry_open': 10.,
         'rsi_14': (90. if i % 5 == 1 else 10.) if s == 'A' else 20.,
         'closing_value': 12. if s == 'A' and i % 5 == 4 else 10.}
        for s in ('A', 'B') for i, day in enumerate(days)
    ])
    path = tmp_path / 'facts.parquet'
    bars.write_parquet(path)
    rule = asdict(SignalAssessmentRules(1, 1, .9, 1))
    def phase(a, b, c):
        return {'train_start': days[a].isoformat(), 'validation_segments': [[days[b].isoformat(), days[c].isoformat()]],
                'rules': rule}
    baseline = FrozenSignalBaseline(path.name, dependency_digest(path), '隔离测试事实', tuple(d.isoformat() for d in days),
                                    phase(0, 12, 24), {**phase(25, 38, 51), 'limits': {
                                        'max_thresholds': 1, 'max_pairs': 0, 'max_review': 2,
                                    }})
    signal = {'id': 'sample', 'name': '样本', 'kind': 'both', 'conditions': [{'left': 'rsi_14', 'op': '>', 'right': 30}]}
    custom_signals.save_one(tmp_path, signal)
    custom_signals.save_one(tmp_path, {**signal, 'id': 'minute', 'timeframe': 'intraday'})
    store = BacktestJobStore(tmp_path)
    catalog = PerformanceCatalog(store)
    queue = SignalJobs(store)
    monkeypatch.setattr(backtest_jobs.settings, 'data_dir', tmp_path)
    monkeypatch.setattr(performance_research, 'get_store', lambda: store)
    monkeypatch.setattr(performance_research, 'admit_request', lambda *args: None)
    app = FastAPI()
    app.state.verified_signal_baseline = baseline
    from types import SimpleNamespace
    app.state.strategy_engine = SimpleNamespace(strategy_definitions=lambda: [])
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.include_router(performance_research.router)
    client = TestClient(app)
    app.dependency_overrides[performance_research.require_management] = lambda: None
    endpoint = '/api/performance-research/signal-scans/confirm'
    def reconcile(baseline=baseline):
        return queue.reconcile(collect_signals(tmp_path), baseline)
    assert reconcile() == 1 and reconcile() == 0
    current, = catalog.versions('signal', 'sample')
    version = int(current['version'])
    assert current['assessment_status'] == 'queued'
    assert client.post(endpoint, json={'versions': [version]}).status_code == 409
    assessment = store.next_queued()
    backtest_jobs._run_job(assessment, store)
    assert store.get(assessment['id'])['state'] == 'succeeded', store.get(assessment['id'])
    current, = catalog.versions('signal', 'sample')
    assert current['assessment_status'] == 'ok' and current['can_scan']
    assert current['metrics']['mean'] == pytest.approx(.2) and current['metrics']['up_share'] == 1
    assert set(current['horizons']) == {'1', '3', '5'}
    assert current['horizons']['3'] == current['metrics']
    events_url = f"/api/performance-research/signal-events/{assessment['id']}"
    first_page = client.get(events_url, params={'limit': 1}).json()
    assert first_page['available'] and first_page['total'] == 2
    assert len(first_page['events']) == 1 and first_page['events'][0]['reason'] is None
    second_page = client.get(events_url, params={'offset': 1, 'limit': 1}).json()
    assert second_page['events'][0]['date'] > first_page['events'][0]['date']
    # 隔离环境没有日线仓库：放大图应返回空 K 线，而不是 500 或整页报错。
    zoomed = client.get(f"{events_url}/zoom", params={'symbol': 'A', 'day': first_page['events'][0]['date']})
    assert zoomed.status_code == 200 and zoomed.json()['bars'] == [] and zoomed.json()['lead'] == 0
    assert client.get(events_url, params={'limit': 101}).status_code == 422
    with store.transaction(assessment['id']) as record:
        detail_rows = record['metrics'].pop('trigger_detail_rows')
    assert client.get(events_url).json() == {'available': False, 'total': 0, 'events': []}
    with store.transaction(assessment['id']) as record:
        record['metrics']['trigger_detail_rows'] = detail_rows
    assert client.post(endpoint, json={'versions': [version, version + 100]}).status_code == 409
    assert store.next_queued() is None
    app.state.verified_signal_baseline = replace(baseline, provenance='尚未对账的换版')
    assert client.post(endpoint, json={'versions': [version]}).status_code == 409
    app.state.verified_signal_baseline = baseline
    for changed in ({**signal, 'archived': True}, {**signal, 'conditions': [{**signal['conditions'][0], 'right': 31}]}):
        custom_signals.save_one(tmp_path, changed)
        assert client.post(endpoint, json={'versions': [version]}).status_code == 409
    custom_signals.save_one(tmp_path, {**signal, 'name': '仅改名'})
    frozen_facts = path.read_bytes()
    path.write_bytes(b'changed facts')
    app.state.verified_signal_baseline = None
    assert client.post(endpoint, json={'versions': [version]}).status_code == 409
    path.write_bytes(frozen_facts)
    # 列表同时包含分钟信号; 这里只关心无基准时的日线信号行。
    row_without_active_baseline = next(
        row for row in client.get('/api/performance-research').json()['objects'] if row['id'] == 'sample'
    )
    assert row_without_active_baseline['can_scan']
    accepted_without_active_baseline = client.post(endpoint, json={'versions': [version]})
    assert accepted_without_active_baseline.status_code == 200, accepted_without_active_baseline.text
    confirmed = accepted_without_active_baseline.json()
    app.state.verified_signal_baseline = baseline
    assert client.post(endpoint, json={'versions': [version]}).json() == confirmed
    scan = store.next_queued()
    assert scan['kind'] == 'signal_scan'
    assert store.recover_interrupted() == 1
    assert queue.retry(scan['id'])['reused']
    backtest_jobs._run_job(store.next_queued(), store)
    assert store.get(scan['id'])['state'] == 'succeeded', store.get(scan['id'])
    assert store.read_result(scan['id'])['variants']
    assert catalog.versions('signal', 'sample')[0]['research_status'] == 'succeeded'
    assert custom_signals.load_one(tmp_path, 'sample')['conditions'][0]['right'] == 30
    assert reconcile(replace(baseline, provenance='独立基准换版')) == 1
    new, old = catalog.versions('signal', 'sample')
    assert new['assessment_status'] == 'queued' and old['research_status'] == 'succeeded'
    assert old['scan_job_id'] == scan['id'] and new['scan_job_id'] is None
    assert catalog.versions('signal', 'minute')[0]['assessment_status'] == 'manual_only'
    custom_signals.delete_one(tmp_path, 'sample')
    assert reconcile(replace(baseline, provenance='独立基准换版')) == 0
    assert not any(row['id'] == 'sample' for row in catalog.list_current())
    changed = store.next_queued()
    path.write_bytes(b'changed after assessment enqueue')
    backtest_jobs._run_job(changed, store)
    failed = store.get(changed['id'])
    assert failed['state'] == 'failed' and '依赖已变化' in failed['error']
    assert queue.retry(changed['id'])['job_id'] == changed['id']
    backtest_jobs._run_job(store.next_queued(), store)
    with pytest.raises(ResearchConflictError, match='重跑上限'):
        queue.retry(changed['id'])
