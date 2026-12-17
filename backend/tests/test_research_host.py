"""Main-app research wiring regression without running unrelated production lifespan services."""
import json
import threading
import time

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_research_factor_confirmation import isolated  # noqa: F401
from test_research_mcp import _write_worker_strategy

from app.api import auth as auth_api
from app.api import backtest_jobs
from app.api.settings import router as settings_router
from app.api.research_host import ResearchHost
from app.config import Settings, settings
from app.services import api_tokens, auth
from app.strategy.config import save_override
from app.strategy.engine import StrategyEngine

EXTERNAL = '/api/research/v1'
PANEL = '/api/panel/research/v1'


def test_research_disabled_by_default():
    from app.main import app

    assert not Settings(_env_file=None).research_enabled
    paths = app.openapi()['paths']
    assert not any(path.startswith((EXTERNAL, PANEL, '/mcp/research')) for path in paths)
    assert not hasattr(app.state, 'research_host')


def test_main_middleware_and_shared_owner(isolated, tmp_path, monkeypatch):  # noqa: F811
    import polars as pl

    from app.main import auth_middleware

    _, store, adapter, _, calls, factor, _ = isolated
    monkeypatch.setattr(backtest_jobs, '_store', store)
    monkeypatch.setattr(auth, 'is_configured', lambda: True)
    monkeypatch.setattr(auth, 'is_valid_session', lambda token: token == 'session')
    _write_worker_strategy(tmp_path)
    engine = StrategyEngine([tmp_path / 'strategies/custom'])
    save_override(tmp_path, 'worker_always_entry', {'basic_filter': {'enabled': False}})
    (tmp_path / 'instruments').mkdir(exist_ok=True)
    pl.DataFrame({'symbol': factor['symbols'], 'name': factor['symbols']}).write_parquet(tmp_path / 'instruments/part.parquet')
    strategy = {key: factor[key] for key in ('snapshot_ref', 'start', 'end')}
    strategy.update(strategy_id='worker_always_entry', candidates=[{'gate': 2}], symbols=list(factor['symbols'][:-1]))
    app = FastAPI()
    app.middleware('http')(auth_middleware)
    record, token = api_tokens.issue_research_token(tmp_path, 'research', ['read:research', 'submit:research'])
    monkeypatch.setattr(settings, 'research_snapshot_publications', json.dumps([
        {'subjects': [record['research_subject']], 'snapshot_ref': factor['snapshot_ref']},
        {'subjects': [record['research_subject']], 'snapshot_ref': {**factor['snapshot_ref'], 'snapshot_id': 'f' * 64}},
    ]))
    # This scenario asserts the unpinned evidence seam; never inherit a local .env pin.
    for key in ('research_calendar_version', 'research_calendar_sha256',
                'research_membership_file', 'research_membership_sha256'):
        monkeypatch.setattr(settings, key, '')
    host = ResearchHost(app, allowed_origins=())
    app.state.research_host = host
    runner = host.make_runner(engine, adapter.repo)
    _, other = api_tokens.issue_research_token(tmp_path, 'other', ['read:research'])
    _, https = api_tokens.issue_research_token(tmp_path, 'https', ['read:research'], mcp_https=True)
    headers = {'Authorization': 'Bearer ' + token}
    cookies = {auth_api.COOKIE_NAME: 'session'}
    with TestClient(app, client=('127.0.0.1', 12345), cookies=cookies) as client:
        assert client.get(f'{EXTERNAL}/capabilities').status_code == 401
        assert client.get(f'{EXTERNAL}/capabilities', headers={'Authorization': 'Bearer ' + https}).status_code == 401
        assert client.get(f'{EXTERNAL}/invented', headers=headers).status_code == 401
        assert client.get(f'{PANEL}/capabilities', headers=headers).status_code == 401
        assert client.post(f'{PANEL}/preflight', json=strategy, headers={'Origin': 'https://wrong.example'}).status_code == 403
        caps = client.get(f'{EXTERNAL}/capabilities', headers=headers).json()
        assert not caps['submission_enabled'] and not caps['execution_advertised']
        assert 'strategy_candidates' not in caps['limits']
        assert 'candidates' not in caps['request_schemas']['strategy']['properties']
        assert 'params' in caps['request_schemas']['strategy']['properties']
        assert 'snapshot_ref' not in caps['request_schemas']['strategy']['properties']
        path = f'{EXTERNAL}/inputs?kind=snapshot&limit=1'
        published = client.get(path, headers=headers).json()
        assert [row['snapshot_ref'] for row in published['items']] == [factor['snapshot_ref']]
        assert published['next_offset'] is None
        discovered, = published['items']
        assert discovered['start'] <= strategy['start'] <= strategy['end'] <= discovered['max_research_end']
        strategy.update(snapshot_ref=discovered['snapshot_ref'], end=discovered['max_research_end'],
                        symbols=[symbol for symbol in discovered['symbols'] if symbol in strategy['symbols']])
        assert client.get(path, headers={'Authorization': 'Bearer ' + other}).json()['items'] == []
        assert client.get(path).status_code == 401
        strategies = client.get(f'{EXTERNAL}/inputs?kind=strategy', headers=headers).json()['items']
        assert any(row['id'] == 'worker_always_entry' for row in strategies)
        assert client.post(f'{EXTERNAL}/preflight', headers=headers, json=strategy).status_code == 503
        assert client.post(f'{PANEL}/preflight', json=strategy).status_code == 503
        backtest_jobs.start_owner()
        try:
            assert not host.ready()  # live legacy owner is not a research runner
        finally:
            backtest_jobs.shutdown_owner()
        backtest_jobs.start_owner(research_runner=runner)
        try:
            assert host.ready()
            caps = client.get(f'{EXTERNAL}/capabilities', headers=headers).json()
            assert caps['submission_enabled'] and caps['execution_advertised']
            rejected = client.post(f'{EXTERNAL}/preflight', headers=headers, json=factor)
            assert rejected.status_code == 422 and rejected.json()['detail']['code'] == 'RESEARCH_CALENDAR_UNVERIFIED'
            balanced = client.post(f'{EXTERNAL}/preflight', headers=headers, json={**strategy, 'objective': 'balanced'})
            assert balanced.status_code == 422
            assert balanced.json()['detail']['missing'] == ['account_activity']
            strategy['objective'] = 'return'
            plan = client.post(f'{EXTERNAL}/preflight', headers=headers, json=strategy)
            assert plan.status_code == 200, plan.text
            assert store.pending_count() == 0 and not calls
            body = {'plan_id': plan.json()['plan_id'], 'idempotency_key': 'main-app'}
            submitted = client.post(f'{EXTERNAL}/tasks', headers=headers, json=body)
            assert submitted.status_code == 202, submitted.text
            task_id = submitted.json()['id']
            assert client.post(f'{EXTERNAL}/tasks', headers=headers, json=body).json()['id'] == task_id
            assert client.get(f'{EXTERNAL}/tasks/{task_id}', headers={'Authorization': 'Bearer ' + other}).status_code == 404
            deadline = time.monotonic() + 25
            while (state := store.get(task_id))['state'] in {'running', 'queued'} and time.monotonic() < deadline:
                time.sleep(.1)
            assert state['state'] == 'succeeded', state.get('error')
            assert state['metrics']['evaluation_calls'] == plan.json()['evaluation_calls']
            external = client.get(f'{EXTERNAL}/tasks/{task_id}/result?limit=1', headers=headers)
            panel = client.get(f'{PANEL}/tasks/{task_id}/result?limit=1')
            assert external.status_code == panel.status_code == 200
            assert external.json() == {key: panel.json()[key] for key in external.json()}
        finally:
            backtest_jobs.shutdown_owner()
        assert not host.ready()
        assert client.post(f'{EXTERNAL}/tasks', headers=headers, json=body).status_code == 503
        assert client.get(f'{EXTERNAL}/tasks/{task_id}/result', headers=headers).status_code == 200
    with TestClient(app, client=('203.0.113.3', 12345)) as public:
        assert public.get(f'{EXTERNAL}/capabilities', headers=headers).status_code == 403


def test_shutdown_retains_owner_lock_while_thread_is_live(monkeypatch):
    class BusyThread:
        def is_alive(self):
            return True

        def join(self, timeout):
            assert timeout == 5.0

    stop = threading.Event()
    lock = object()
    monkeypatch.setattr(backtest_jobs, '_stop_event', stop)
    monkeypatch.setattr(backtest_jobs, '_owner_thread', BusyThread())
    monkeypatch.setattr(backtest_jobs, '_owner_lock_stream', lock)
    monkeypatch.setattr(backtest_jobs, '_owner_has_research', True)
    assert backtest_jobs.research_owner_ready()
    backtest_jobs.shutdown_owner()
    assert not backtest_jobs.research_owner_ready()
    assert backtest_jobs._owner_lock_stream is lock


def test_management_research_token_lifecycle(tmp_path, monkeypatch):
    from app.api.research_tasks import make_research_router
    from app.services.backtest_job_store import BacktestJobStore
    from app.services.research_access import ResearchTasks
    from app.services.api_gateway import evaluate

    monkeypatch.setattr(auth, 'is_configured', lambda: True)
    monkeypatch.setattr(auth, 'is_valid_session', lambda token: token == 'admin')
    app = FastAPI()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.include_router(settings_router)
    router = make_research_router(ResearchTasks(BacktestJobStore(tmp_path), tmp_path), lambda _: '127.0.0.1')
    router.add_api_route('/future', lambda: {'ok': True})
    app.include_router(router)
    path = '/api/settings/research-tokens'
    body = {'name': 'agent', 'scopes': ['read:research']}
    with TestClient(app, client=('127.0.0.1', 12345)) as client:
        assert client.post(path, json=body).status_code == 401
        assert client.get(f'{EXTERNAL}/future').status_code == 401
        client.cookies.set(auth_api.COOKIE_NAME, 'admin')
        assert client.post(path, json=body, headers={'Origin': 'https://wrong.invalid'}).status_code == 403
        issued = client.post(path, json=body)
        assert issued.status_code == 200 and issued.headers['cache-control'] == 'no-store'
        old = issued.json()
        headers = {'Authorization': 'Bearer ' + old['plaintext']}
        assert client.get(path, headers=headers).status_code == 403
        assert evaluate(tmp_path, 'POST', '/api/events/ticket', old['plaintext'])['status'] == 401
        assert client.get(f'{EXTERNAL}/capabilities', headers=headers).status_code == 200
        assert client.get(f'{EXTERNAL}/future', headers=headers).status_code == 200
        assert client.get('/api/settings/api-tokens').json()['tokens'] == []
        assert old['plaintext'] not in client.get(path).text
        assert old['plaintext'] not in (tmp_path / 'user_data/api_tokens.json').read_text()
        assert client.delete('/api/settings/api-tokens/' + old['token']['id']).status_code == 404
        rotate = {**body, 'rotate_token_id': old['token']['id']}
        assert client.post(path, json={**rotate, 'scopes': ['submit:research']}).status_code == 400
        replacement = client.post(path, json=rotate).json()
        assert replacement['token']['research_subject'] == old['token']['research_subject']
        assert client.get(f'{EXTERNAL}/capabilities', headers=headers).status_code == 401
        new = {'Authorization': 'Bearer ' + replacement['plaintext']}
        assert client.get(f'{EXTERNAL}/capabilities', headers=new).status_code == 200
        assert client.delete(path + '/' + replacement['token']['id']).status_code == 200
        assert client.get(f'{EXTERNAL}/capabilities', headers=new).status_code == 401


def _blocked_worker(task, events, cancel):
    import os
    from pathlib import Path

    Path(task['marker']).write_text(str(os.getpid()))
    time.sleep(60)  # Deliberately ignores cooperative cancellation.


def test_spawn_supervisor_reclaims_blocked_research(tmp_path, monkeypatch):
    from pathlib import Path

    import psutil
    import pytest

    from app.backtest import worker

    monkeypatch.setattr(worker, '_worker_entry', _blocked_worker)
    monkeypatch.setattr(worker, '_CANCEL_GRACE_SECONDS', .2)
    original_sampler = worker._native_tree_rss
    for mode, expected in [('timeout', 'RESEARCH_DEADLINE'), ('memory', 'RESEARCH_RSS_LIMIT'),
                           ('cancel', 'WORKER_INTERRUPTED')]:
        marker = tmp_path / mode
        task = {'kind': 'agent_research', 'marker': str(marker),
                'deadline': time.monotonic() + (8 if mode == 'timeout' else 15)}
        # Sample real RSS only once the real spawned process reaches the blocked operation.
        monkeypatch.setattr(worker, '_native_tree_rss', lambda pid: original_sampler(pid) if marker.exists() else 0)

        class Intent:
            def is_set(self):
                return mode == 'cancel' and marker.exists()

        with pytest.raises(worker.BacktestWorkerError) as failure:
            worker.run_worker_task(task, cancel_event=Intent(), rss_limit_bytes=1 if mode == 'memory' else 1024**3)
        assert failure.value.code == expected
        assert not psutil.pid_exists(int(Path(marker).read_text()))


def test_research_timeout_settings_from_environment(monkeypatch):
    import pytest
    from pydantic import ValidationError

    monkeypatch.setenv("RESEARCH_SLOT_WAIT_SECONDS", "180")
    monkeypatch.setenv("RESEARCH_TIMEOUT_SECONDS", "240")
    configured = Settings(_env_file=None)
    assert (configured.research_slot_wait_seconds, configured.research_timeout_seconds) == (180, 240)
    monkeypatch.setenv("RESEARCH_SLOT_WAIT_SECONDS", "0")
    with pytest.raises(ValidationError, match="research_slot_wait_seconds"):
        Settings(_env_file=None)
