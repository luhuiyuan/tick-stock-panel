from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from time import monotonic

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import engine_jobs
from app.api.research_tasks import make_research_router
from app.backtest.factor import FactorBacktestService
from app.config import settings
from app.services import heavy_job_limiter
from app.services import research_factor_confirmation as confirmation
from app.services.api_tokens import issue_research_token
from app.services.backtest_job_store import BacktestJobError, BacktestJobStore
from app.services.engine_jobs.manager import EngineJobManager
from app.services.research_access import ResearchTasks
from app.services.research_execution import execute_claimed_research
from app.services.research_factor_evidence import CalendarEvidence, MembershipEvidence
from app.services.research_native_adapters import NativeResearchAdapters
from app.services.research_plan import ResearchPlanAdmission
from app.tickflow.repository import DataStore, KlineRepository


class Evidence:
    def __init__(self, axis, symbols):
        self.axis, self.symbols = axis, symbols
        self.calendar_revision, self.membership_revision = 'cal1', 'pool1'
        self.change_contents = False

    def calendar(self, start, end):
        if self.calendar_revision:
            return CalendarEvidence('controlled-calendar', self.calendar_revision, start, end, self.axis)
        return None

    def membership(self, series, signal_dates):
        if not self.membership_revision:
            return None
        return MembershipEvidence('controlled-pool', self.membership_revision, {
            d: (self.symbols[:3] if self.change_contents or d == self.axis[33] else self.symbols) for d in signal_dates
        })


@pytest.fixture
def isolated(tmp_path, monkeypatch, request):
    monkeypatch.setattr(settings, 'data_dir', tmp_path)
    monkeypatch.setattr(heavy_job_limiter, '_memory_admission_ok', lambda: True)
    start = date(2025, 1, 6)
    axis = getattr(request, "param", None)
    days = axis(start) if axis else tuple(d for i in range(96) if (d := start + timedelta(days=i)).weekday() < 5)[:64]
    symbols = tuple(f'60000{j}.SH' for j in range(5))
    rows = []
    prices = [40.] * 5
    for i, day in enumerate(days):
        for j, sym in enumerate(symbols):
            prices[j] *= 1 + (j + 1) * (.003 if i % 4 else -.004)
            if i == 39 or (i == 45 and j == 2) or (j == 4 and i > 0):
                continue
            rows.append({'symbol': sym, 'date': day, **dict.fromkeys(('open', 'high', 'low', 'close'), round(prices[j], 2)),
                         'volume': float(1000 + (j if i % 3 else -j) * 100), 'amount': 500000.})
    repo = KlineRepository(DataStore(tmp_path))
    repo.append_daily(pl.DataFrame(rows))
    adjust = tmp_path / 'adj_factor' / 'all.parquet'
    adjust.parent.mkdir(exist_ok=True)
    pl.DataFrame({'symbol': symbols, 'trade_date': [days[0]] * len(symbols), 'ex_factor': [1.] * len(symbols)}).write_parquet(adjust)
    scope = {'market_id': 'cn.equity', 'asset_class': 'equity',
             'instrument_ids': [f'cn-stock-{sym.lower()}' for sym in symbols],
             'start': f'{days[0]}T00:00:00+08:00', 'end': f'{days[-1] + timedelta(days=1)}T00:00:00+08:00'}
    source = {'expected_provider': 'local_archive', 'symbols': [
        {'symbol': sym, 'instrument_id': iid, 'venue_id': 'XSHG'} for sym, iid in zip(symbols, scope['instrument_ids'], strict=True)
    ]}
    capture = {'idempotency_key': 'controlled-c2', 'nodes': [{'node_id': 'prices', 'capture': {'datasets': [
        {**source, 'kind': 'tsp_repository_daily', 'layout': 'daily_raw_v1',
         'request': {**scope, 'dataset_id': 'daily-raw', 'record_type': 'bar', 'price_basis': 'raw', 'timeframe': '1d'}},
        {**source, 'kind': 'tsp_repository_factors', 'layout': 'event_factors_v1', 'representation': 'cumulative_forward',
         'baseline_date': str(days[0]), 'request': {**scope, 'dataset_id': 'factors', 'record_type': 'adjustment_factor'}},
    ]}}]}
    manager = EngineJobManager(tmp_path, autostart=False)
    store = BacktestJobStore(tmp_path)
    evidence = Evidence(days[1:], symbols)
    adapter = NativeResearchAdapters(tmp_path, None, repo, factor_evidence=evidence)
    calls = []
    native = FactorBacktestService._compute_missing_factors

    def observed(*args, **kwargs):
        calls.append(True)
        return native(*args, **kwargs)

    monkeypatch.setattr(FactorBacktestService, '_compute_missing_factors', staticmethod(observed))
    app = FastAPI()
    app.state.engine_job_manager = manager
    app.include_router(engine_jobs.router)
    app.include_router(make_research_router(ResearchTasks(store, tmp_path, admission=ResearchPlanAdmission(store, adapter.resolve)),
                                           lambda _: '127.0.0.1'))
    _, token = issue_research_token(tmp_path, 'controlled-c2', ['read:research', 'submit:research', 'cancel:research'])
    try:
        with TestClient(app, client=('127.0.0.1', 12345)) as api:
            jobs = '/api/engine-jobs'
            preview = api.post(f'{jobs}/preview', json=capture)
            assert preview.status_code == 200, preview.text
            job = api.post(jobs, params={'expected_plan_id': preview.json()['plan_id']}, json=capture)
            assert job.status_code == 200, job.text
            job_id = job.json()['job_id']
            for _ in range(6):
                manager.run_once()
            snap = api.get(f'{jobs}/{job_id}/snapshots/prices')
            assert snap.status_code == 200, api.get(f'{jobs}/{job_id}').text
            api.headers['Authorization'] = f'Bearer {token}'
            request = {'snapshot_ref': {'job_id': job_id, 'node_id': 'prices', 'snapshot_id': snap.json()['snapshot_id']},
                       'start': str(days[1]), 'end': str(days[-1]), 'symbols': symbols,
                       'research_series': 'same-series', 'factor_mode': 'independent_confirmation',
                       'factor_exploration': {'holding_period': 1, 'train_ratio': .5,
                                              'drafts': {'draft_price': {'formula': 'close'},
                                                         'draft_volume': {'formula': 'volume'},
                                                         'draft_flat': {'formula': 'close - close'}},
                                              'directions': {name: 'positive' for name in ('draft_price', 'draft_volume', 'draft_flat')},
                                              'combinations': [{'draft_price': 2, 'draft_volume': 1}]}}
            yield api, BacktestJobStore(tmp_path), adapter, evidence, calls, request, days
    finally:
        assert manager.shutdown()
        repo.db.close()


PREFIX = '/api/research/v1'


def preflight(api, request, status=200):
    result = api.post(f'{PREFIX}/preflight', json=request)
    assert result.status_code == status, result.text
    return result.json()


def submit(api, plan, key, status=202):
    result = api.post(f'{PREFIX}/tasks', json={'plan_id': plan['plan_id'], 'idempotency_key': key})
    assert result.status_code == status, result.text
    return result.json()


def execute(store, adapter, job):
    assert store.next_queued(research_enabled=True)['id'] == job['id']
    execute_claimed_research(store, job['id'], deadline=monotonic() + 30, resolve=adapter.resolve, run=adapter.run)


def test_confirmation_on_reopened_published_snapshot(isolated):
    api, store, adapter, source, calls, request, days = isolated
    plan = preflight(api, request)
    frozen = plan['factor_confirmation_plan']
    assert 'execution_payload' not in plan and not calls
    assert frozen['training_end'] == str(days[31])
    assert frozen['holdout'] == {'start': str(days[32]), 'end': str(days[-1])}
    assert frozen['test_family']['minimum_sections'] == 12
    assert len(frozen['test_family']['candidate_ids']) == 4
    job = submit(api, plan, 'success')
    assert submit(api, plan, 'success')['id'] == job['id']
    assert preflight(api, request, 409)['detail']['code'] == 'RESEARCH_HOLDOUT_REUSE'
    execute(store, adapter, job)
    state = store.get(job['id'])
    assert state['state'] == 'succeeded', state['error']
    assert calls == [True] and state['metrics']['evaluation_calls'] == 4
    items = api.get(f"{PREFIX}/tasks/{job['id']}/result").json()['items']
    assert items[0]['confirmation_summary'] == {'planned_tests': 4, 'testable_tests': 3, 'time_autocorrelation_adjusted': False}
    flat, price, _, combo = items[1:]
    assert not flat['confirmation_test']['testable'] and flat['confirmation_test']['p_value'] is None
    assert price['training_diagnostic']['boundary_excluded_sections'] == 2
    assert price['coverage']['expected'] == 148
    assert price['coverage']['valid_price_labels'] < price['coverage']['expected']
    missing = next(row for row in price['periods'] if row['entry'] == str(days[39]))
    assert missing['exit'] == str(days[40]) and len(missing['missing_price_symbols']) == 5
    individual = next(row for row in price['periods'] if row['entry'] == str(days[45]))
    assert individual['missing_price_symbols'] == ['600002.SH', '600004.SH']
    assert price['out_of_window_observations'] == 10 and price['out_of_window_sections'] == 2
    limited = next(row for row in combo['periods'] if row['signal'] == str(source.axis[33]))
    assert set(limited['factor_values']) <= set(request['symbols'][:3])
    assert 0 <= combo['confirmation_test']['p_value'] <= combo['confirmation_test']['q_value'] <= 1
    assert store.delete(job['id'])
    assert preflight(api, request, 409)['detail']['code'] == 'RESEARCH_HOLDOUT_REUSE'


def test_strict_missing_evidence_and_version_drift_do_not_evaluate(isolated):
    api, store, adapter, source, calls, request, _ = isolated
    source.calendar_revision = None
    assert preflight(api, request, 422)['detail']['code'] == 'RESEARCH_CALENDAR_UNVERIFIED'
    source.calendar_revision, source.membership_revision = 'cal1', None
    assert preflight(api, request, 422)['detail']['code'] == 'RESEARCH_MEMBERSHIP_UNVERIFIED'
    source.membership_revision = 'pool1'
    settings = request['factor_exploration']
    unsupported = {**request, 'factor_exploration': {**settings, 'drafts': {
        **settings['drafts'], 'draft_price': {'formula': 'rank(close)'},
    }}}
    assert preflight(api, unsupported, 422)['detail']['code'] == 'RESEARCH_DEPENDENCIES_UNVERIFIED'
    assert store.pending_count() == 0
    plan = preflight(api, request)
    source.change_contents = True
    assert submit(api, plan, 'drift', 409)['detail']['code'] == 'PLAN_INPUT_DRIFT'
    source.change_contents = False
    job = submit(api, plan, 'drift')
    source.calendar_revision = 'cal2'
    execute(store, adapter, job)
    state = store.get(job['id'])
    assert state['error'] == 'PLAN_INPUT_DRIFT' and not state['result_path'] and not state['metrics'] and not calls
    next_plan = preflight(api, request)
    assert submit(api, next_plan, 'new')['state'] == 'queued'


def test_holdout_concurrent_admission_and_restart(tmp_path):
    store = BacktestJobStore(tmp_path)
    window = {'series': 's', 'start': '2025-01-01', 'end': '2025-03-01',
              'holdout_start': '2025-02-01', 'holdout_end': '2025-03-01'}

    def reserve(key, subject='a', segment=window):
        try:
            return store.submit_research(subject=subject, idempotency_key=key, plan_fingerprint=key,
                                         config={'execution_payload': {'factor_series_window': segment}})
        except BacktestJobError as exc:
            return exc.code

    with ThreadPoolExecutor(max_workers=2) as pool:
        rows = list(pool.map(reserve, ['one', 'two']))
    assert 'RESEARCH_HOLDOUT_REUSE' in rows
    winner = next(row for row in rows if isinstance(row, dict))
    assert reserve(winner['config']['plan_fingerprint'])['id'] == winner['id']
    assert store.get(winner['id'])['state'] == 'queued'
    assert reserve('three') == 'RESEARCH_HOLDOUT_REUSE'
    assert store.next_queued(research_enabled=True)['id'] == winner['id']
    assert BacktestJobStore(tmp_path).recover_interrupted() == 1
    new = reserve('three')
    assert store.mark_cancel_requested(new['id'])
    exploration = reserve('explore', segment={**window, 'holdout_start': None, 'holdout_end': None})
    store.next_queued(research_enabled=True)
    path = store.write_result(exploration['id'], {'result_id': 'exploration', 'items': []})
    with store.transaction(exploration['id']) as row:
        row.update(state='succeeded', result_path=path)
    assert store.delete(exploration['id'])
    assert reserve('reuse', segment={**window, 'holdout_start': '2025-02-12'}) == 'RESEARCH_HOLDOUT_REUSE'
    other = reserve('other', subject='b')
    assert other['state'] == 'queued'
    assert BacktestJobStore(tmp_path).recover_interrupted() == 1
    assert store.get(other['id'])['state'] == 'interrupted'
    assert reserve('after-restart', subject='b')['state'] == 'queued'


def test_student_and_by_thresholds():
    family = {'minimum_sections': 12, 'minimum_end_to_end_coverage': .5, 'sample_std_must_exceed': 1e-12}
    values = [.2, .4, .6, -.2] * 3
    a = confirmation.test(values, 15, .5, family)
    assert a['valid_sections'] == 12 and a['missing_sections'] == 3
    assert a['p_value'] == pytest.approx(.0171804873430131)
    b = confirmation.test([.1, .3, -.2, .2] * 3, 12, .6, family)
    assert b['testable']
    c = confirmation.test(values[:-1], 12, .49, family)
    assert c['reasons'] == ['INSUFFICIENT_END_TO_END_COVERAGE', 'INSUFFICIENT_RANK_IC_SECTIONS']
    assert confirmation.test([.5] * 12, 12, 1, family)['reasons'] == ['INSUFFICIENT_RANK_IC_VARIATION']
    assert confirmation.test([.5, .5 + 1e-13] * 6, 12, 1, family)['p_value'] is None
    assert confirmation.test([], 12, None, family)['reasons'][0] == 'COVERAGE_UNDETERMINED'
    report = confirmation.adjust([{'confirmation_test': t} for t in (a, b, c)])
    assert report['planned_tests'] == 3 and report['testable_tests'] == 2
    assert a['q_value'] == pytest.approx(min(a['p_value'] * 3, b['p_value'] * 1.5))
    assert b['q_value'] == pytest.approx(b['p_value'] * 1.5)
    assert c['q_value'] is None


def test_high_conditional_coverage_cannot_substitute_for_end_to_end():
    from app.services.research_factor_exploration import Exploration, prepare

    axis = [(date(2025, 1, 1) + timedelta(days=i)).isoformat() for i in range(54)]
    settings = Exploration(directions={'close': 'positive'}, holding_period=1, train_ratio=.5)
    symbols = ['a', 'b', 'c']
    plan = confirmation.freeze(prepare(settings, ['close'], symbols, axis), 's', dict.fromkeys(axis, symbols), {}, {})
    rows = {day: {symbol: {'close': j, 'open': (10.0 + j * (i % 2))} for j, symbol in enumerate(symbols)}
            for i, day in enumerate(axis[:41])}
    result = confirmation.evaluate(plan['candidates'][0], plan, rows)
    assert result['coverage'] == {'expected': 75, 'valid_price_labels': 36, 'valid_factor_and_label': 36,
                                  'price_coverage': .48, 'conditional_factor_coverage': 1, 'end_to_end_coverage': .48}
    assert result['confirmation_test']['valid_sections'] == 12
    assert result['confirmation_test']['reasons'] == ['INSUFFICIENT_END_TO_END_COVERAGE']
    assert result['confirmation_test']['p_value'] is None
