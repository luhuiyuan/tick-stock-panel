"""Loopback-only protocol acceptance, using the separately locked MCP SDK."""
import asyncio
import os
import socket
import ssl
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx
import polars as pl
import pytest
import uvicorn
from backtest.test_worker_process import _write_worker_strategy
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_research_factor_confirmation import execute, isolated  # noqa: F401

from app.api.research_mcp import make_research_mcp_https
from app.api.research_tasks import make_panel_research_router, make_research_router
from app.services import api_gateway, api_tokens
from app.services.research_access import ResearchTasks
from app.services.research_discovery import Publication, snapshots
from app.services.research_plan import ResearchPlanAdmission
from app.services.research_strategy_parameters import describe_strategy_parameters
from app.strategy.config import save_override
from app.strategy.engine import StrategyEngine

SCOPES = ['read:research', 'submit:research', 'cancel:research']


@contextmanager
def serve(app, tls):
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
        cert, key = tls or (None, None)
        server = uvicorn.Server(uvicorn.Config(app, ssl_certfile=cert, ssl_keyfile=key, proxy_headers=False,
                                               access_log=False, log_level='warning'))
        thread = threading.Thread(target=server.run, kwargs={'sockets': [sock]}, daemon=True)
        thread.start()
        try:
            for _ in range(200):
                if server.started:
                    break
                assert thread.is_alive()
                time.sleep(.01)
            assert server.started
            yield port
        finally:
            server.should_exit = True
            thread.join(5)
            assert not thread.is_alive()


def test_https_disabled_without_importing_sdk(tmp_path):
    from app.services.backtest_job_store import BacktestJobStore

    tasks = ResearchTasks(BacktestJobStore(tmp_path), tmp_path)
    assert make_research_mcp_https(tasks) is None
    with pytest.raises(ValueError, match='allowlist'):
        make_research_mcp_https(tasks, enabled=True)


def test_d2_loopback_protocol(isolated, tmp_path, monkeypatch):  # noqa: F811
    mcp = pytest.importorskip('mcp')
    httpx2 = pytest.importorskip('httpx2')
    from mcp.client.stdio import stdio_client
    from mcp.client.streamable_http import streamable_http_client

    _, store, adapter, evidence, _, factor, days = isolated
    _write_worker_strategy(tmp_path)
    engine = StrategyEngine([tmp_path / 'strategies/custom'])
    save_override(tmp_path, 'worker_always_entry', {'basic_filter': {'enabled': False}})
    adapter.engine = engine
    (tmp_path / "instruments").mkdir(exist_ok=True)
    pl.DataFrame({"symbol": factor["symbols"], "name": factor["symbols"]}).write_parquet(tmp_path / "instruments/part.parquet")
    local_record, local = api_tokens.issue_research_token(tmp_path, 'stdio', SCOPES)
    owner, remote = api_tokens.issue_research_token(tmp_path, 'https', SCOPES, mcp_https=True)
    publication = Publication(subjects={local_record['research_subject'], owner['research_subject']},
                              snapshot_ref=factor['snapshot_ref'])
    tasks = ResearchTasks(store, tmp_path, admission=ResearchPlanAdmission(store, adapter.resolve),
                          describe_strategy=lambda key: describe_strategy_parameters(tmp_path, engine, key),
                          describe_factors=adapter.describe_factors,
                          discover_inputs=lambda subject, kind: snapshots(tmp_path, [publication], subject)
                          if kind == 'snapshot' else iter(()))
    local_app = FastAPI()
    local_app.include_router(make_research_router(tasks, lambda request: request.client.host))
    local_app.include_router(make_panel_research_router(store, valid_session=lambda r: r.cookies.get('sid') == 'fixture',
                                                       allow_cancel=lambda _: False))
    _, reader = api_tokens.issue_research_token(tmp_path, 'reader', ['read:research'], mcp_https=True)
    cert, key = tmp_path / 'cert.pem', tmp_path / 'key.pem'
    subprocess.run(['openssl', 'req', '-new', '-x509', '-nodes', '-newkey', 'rsa:2048', '-days', '1',
                    '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
                    '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True, timeout=15)
    tls_context = ssl.create_default_context(cafile=str(cert))
    strategy = {k: factor[k] for k in ('snapshot_ref', 'start', 'end', 'symbols')}
    strategy.update(strategy_id='worker_always_entry', candidates=[{'gate': 2}])
    strategy['symbols'] = strategy['symbols'][:-1]  # The fifth symbol has no bars after the first day.
    factor = {**factor, 'factor_mode': 'exploration', 'symbols': strategy['symbols']}
    factor['factor_exploration'] = {**factor['factor_exploration'], 'combinations': [
        {'draft_price': 2, 'draft_volume': 1}, {'draft_price': 1, 'draft_volume': 2},
    ]}
    pool = {k: factor[k] for k in ('snapshot_ref', 'start', 'end', 'symbols', 'research_series')}
    pool['signal_dates'] = [str(days[2]), str(days[3])]
    pool['symbols'] = [*strategy['symbols'], '600004.SH']
    repo = Path(__file__).resolve().parents[2]
    source = str(repo / 'mcp-server/src')

    async def result(session, name, args=None, error=None):
        returned = await session.call_tool('research_' + name, args or {})
        if error:
            assert returned.is_error and error in returned.content[0].text, returned
            assert remote not in returned.content[0].text
            return
        assert not returned.is_error, returned
        return returned.structured_content

    async def lifecycle(session, body, name):
        plan = await result(session, 'preflight', {'request': body})
        assert store.pending_count() == 0 and 'execution_payload' not in plan
        args = {'plan_id': plan['plan_id'], 'idempotency_key': name}
        row = await result(session, 'submit', args)
        job = {'job_id': row['id']}
        assert (await result(session, 'submit', args))['id'] == row['id']
        assert (await result(session, 'status', job))['state'] == 'queued'
        await result(session, 'result', job, error='RESULT_NOT_READY')
        execute(store, adapter, row)
        status = await result(session, 'status', job)
        page = await result(session, 'result', {**job, 'limit': 1})
        assert status['state'] == 'succeeded' and status['evaluation_calls'] == plan['evaluation_calls'], status
        assert page['total'] > 1 and page['next_offset'] == 1
        next_page = await result(session, 'result', {**job, 'limit': 1, 'offset': 1})
        assert next_page['result_id'] == page['result_id'] and next_page['items'] != page['items']
        with TestClient(local_app, cookies={'sid': 'fixture'}) as panel:
            same = panel.get(f"/api/panel/research/v1/tasks/{row['id']}/result?limit=1").json()
            assert {k: same[k] for k in page} == page
        print(name, row['id'], page['result_id'], status['evaluation_calls'], page['total'],
              'snapshot', body['snapshot_ref']['snapshot_id'], flush=True)
        return row['id']

    with serve(local_app, None) as local_port:
        local_base = f'http://127.0.0.1:{local_port}'

        async def stdio():
            params = mcp.StdioServerParameters(command=sys.executable, args=['-m', 'tsp_mcp_server.research_stdio'],
                                               env={**os.environ, 'PYTHONPATH': source + os.pathsep + os.environ.get('PYTHONPATH', ''),
                                                    'TSP_RESEARCH_BASE': local_base, 'TSP_RESEARCH_TOKEN': local})
            async with stdio_client(params) as streams, mcp.ClientSession(*streams) as session:
                await session.initialize()
                tools = (await session.list_tools()).tools
                assert len(tools) == 14 and all(tool.name.startswith('research_') for tool in tools)
                assert {'research_data_status', 'research_strategy_ranking', 'research_evolution_guide'} <= {tool.name for tool in tools}
                caps = await result(session, 'capabilities')
                assert caps['transports']['research_stdio']
                guide = await result(session, 'evolution_guide')
                assert guide['version'] == 'evolution-v1' and guide['limits'] == caps['limits']
                assert {tool for step in guide['steps'] for tool in step.get('tools', [])} <= {tool.name for tool in tools}
                found, = (await result(session, 'list_inputs', {'kind': 'snapshot'}))['items']
                discovered = {**strategy, 'snapshot_ref': found['snapshot_ref'], 'end': found['max_research_end']}
                assert discovered['snapshot_ref'] == factor['snapshot_ref']
                assert set(discovered['symbols']) <= set(found['symbols'])
                params = await result(session, 'strategy_parameters', {'strategy_id': strategy['strategy_id']})
                return await lifecycle(session, {**discovered, 'expected_strategy_version': params['strategy_version']}, 'stdio-strategy')

        strategy_job = asyncio.run(stdio())
        # The OS assigns the port; Host is fixed independently of that port for tests.
        https_app = make_research_mcp_https(tasks, enabled=True, host='127.0.0.1', allowed_peers=frozenset({'127.0.0.1'}))
        unlisted = TestClient(https_app, base_url='https://127.0.0.1', client=('192.0.2.5', 43210))
        cleartext = TestClient(https_app, base_url='http://127.0.0.1', client=('127.0.0.1', 43210))
        try:
            assert unlisted.get('/mcp/research/v1').status_code == 403
            assert cleartext.get('/mcp/research/v1').status_code == 403
        finally:
            unlisted.close()
            cleartext.close()
        with serve(https_app, (str(cert), str(key))) as port:
            url = f'https://127.0.0.1:{port}/mcp/research/v1'
            bearer = {'Authorization': 'Bearer ' + remote, 'Host': '127.0.0.1'}
            with httpx.Client(verify=tls_context, trust_env=False) as client:
                assert client.get(url).status_code == 403  # Wrong Host (includes port).
                assert client.get(url, headers={'Host': '127.0.0.1'}).status_code == 401
                assert client.get(url, headers={**bearer, 'Origin': 'https://unapproved.invalid'}).status_code == 403
                assert client.get(url, headers={**bearer, 'X-Forwarded-For': '127.0.0.1'}).status_code == 403
                assert client.get(url + '?ignored=x', headers={**bearer, 'Authorization': 'Bearer ' + local}).status_code == 401
                assert client.get(url.replace('/mcp/research/v1', '/docs'), headers=bearer).status_code == 404
                assert client.get(local_base + '/api/research/v1/capabilities', headers=bearer).status_code == 401
                assert client.get(local_base + '/api/panel/research/v1/tasks', headers=bearer,
                                  cookies={'sid': 'fixture'}).status_code == 401
                assert api_gateway.evaluate(tmp_path, 'POST', '/api/events/ticket', remote)['status'] == 401

            @contextmanager
            def adapter_without_evidence():
                adapter.factor_evidence = None
                try:
                    yield
                finally:
                    adapter.factor_evidence = evidence

            async def https():
                async with (httpx2.AsyncClient(verify=tls_context, trust_env=False, headers=bearer) as client,
                            streamable_http_client(url, http_client=client) as streams,
                            mcp.ClientSession(*streams) as session):
                    await session.initialize()
                    assert len((await session.list_tools()).tools) == 14
                    await result(session, 'result', {'job_id': strategy_job, 'limit': 101}, error='INVALID_PAGE')
                    https_caps = await result(session, 'capabilities')
                    assert https_caps['transports']['https_mcp']
                    https_guide = await result(session, 'evolution_guide')
                    assert https_guide['version'] == 'evolution-v1' and https_guide['limits'] == https_caps['limits']
                    found, = (await result(session, 'list_inputs', {'kind': 'snapshot'}))['items']
                    assert found['snapshot_ref'] == factor['snapshot_ref']
                    await result(session, 'status', {'job_id': strategy_job}, error='NOT_FOUND')
                    await result(session, 'result', {'job_id': strategy_job}, error='NOT_FOUND')
                    await result(session, 'cancel', {'job_id': strategy_job}, error='NOT_FOUND')
                    catalog = await result(session, 'factor_inputs', {'pool_probe': pool})
                    assert catalog['items'] and catalog['verified_pool']['historical_membership']['revision']
                    with adapter_without_evidence():
                        await result(session, 'factor_inputs', {'pool_probe': pool}, error='RESEARCH_CALENDAR_UNVERIFIED')
                    history = await result(session, 'history')
                    assert history['total'] == 0
                    factor_job = await lifecycle(session, {**factor, 'snapshot_ref': found['snapshot_ref'],
                                                           'end': found['max_research_end']}, 'https-factor')
                    assert (await result(session, 'history', {'limit': 1}))['items'][0]['id'] == factor_job
                    queued = store.submit_research(subject=owner['research_subject'], idempotency_key='cancel-me',
                                                   plan_fingerprint='fixture', config={})
                    assert await result(session, 'cancel', {'job_id': queued['id']}) == {'accepted': True}
                    return factor_job, queued['id']

            factor_job, cancelled = asyncio.run(https())
            with store.connection() as conn:
                assert conn.execute('SELECT job_id, actor, subject FROM research_cancel_audit').fetchall() == [
                    (cancelled, owner['research_subject'], owner['research_subject'])]
            rotated, replacement = api_tokens.issue_research_token(tmp_path, 'rotated', ['read:research'],
                                                                   mcp_https=True, rotate_token_id=owner['id'])
            with httpx.Client(verify=tls_context, trust_env=False) as client:
                probe = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/call',
                         'params': {'name': 'research_status', 'arguments': {'job_id': factor_job}}}
                headers = {**bearer, 'Accept': 'application/json, text/event-stream'}
                assert client.post(url, json=probe, headers=headers).status_code == 401
                headers['Authorization'] = 'Bearer ' + replacement
                assert client.post(url, json=probe, headers=headers).json()['result']['structuredContent']['id'] == factor_job
                probe['params']['name'] = 'research_cancel'
                assert 'RESEARCH_FORBIDDEN' in client.post(url, json=probe, headers=headers).text
                headers['Authorization'] = 'Bearer ' + reader
                assert 'NOT_FOUND' in client.post(url, json={**probe, 'params': {**probe['params'], 'name': 'research_status'}},
                                                  headers=headers).text
                monkeypatch.setenv('OPEN_API_RATE_LIMIT_PER_MIN', '1')
                headers['Authorization'] = 'Bearer ' + replacement
                assert client.post(url, json=probe, headers=headers).status_code == 429
                assert api_tokens.revoke_token(tmp_path, rotated['id'])
                assert client.post(url, json=probe, headers=headers).status_code == 401
