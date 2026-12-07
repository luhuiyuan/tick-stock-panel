from datetime import date
from pathlib import Path

import pytest

from app.api import backtest_jobs
from app.backtest.strategy import StrategyBacktestConfig
from app.backtest.worker import encode_backtest_config
from app.services.backtest_job_store import BacktestJobStore
from app.services.engine_jobs.daily_snapshot import DailySnapshotRef
from app.services.performance_queue import (
    PerformanceQueue,
    ResearchConflictError,
    dependency_digest,
)


def _register(queue, tmp_path, batch="batch"):
    path = tmp_path / "signal.json"
    path.write_text("locked")
    config = StrategyBacktestConfig(
        strategy_id="", symbols=["600000.SH"], start=date(2024, 1, 2), end=date(2024, 2, 1),
        mode="full", entry_fill="open_t+1", exit_fill="open_t+1",
        snapshot=DailySnapshotRef(job_id="a" * 64, node_id="daily", snapshot_id="b" * 64),
        research_strategy={"entry_signals": ["csg_a"], "max_hold_days": 3},
    )
    return queue.register(encode_backtest_config(config), baseline="base-v1", versions={"csg_a": "3"},
                          template="sell-v1", batch=batch, dependencies={path.name: dependency_digest(path)})


def test_batch_confirmation_atomic_idempotent_and_preserves_manual_fifo(tmp_path):
    store = BacktestJobStore(tmp_path, max_jobs=1)
    queue = PerformanceQueue(store)
    first = _register(queue, tmp_path)
    second = _register(queue, tmp_path, "second")
    with pytest.raises(ResearchConflictError, match="不存在"):
        queue.confirm([first, "unknown"])
    assert store.list() == []
    assert [p["status"] for p in queue.list()] == ["awaiting_confirmation"] * 2
    confirmed = queue.confirm([first, second])
    assert queue.confirm([first, second]) == confirmed
    old = store.create(request_key="old", kind="strategy", config={})
    new = store.create(request_key="new", kind="strategy", config={})
    assert store.next_queued()["id"] == old["id"]
    assert store.next_queued()["id"] == new["id"]
    assert store.recover_interrupted() == 2
    store.cleanup()
    assert store.next_queued()["id"] == confirmed[0]["job_id"]
    assert store.recover_interrupted() == 1
    assert queue.retry(confirmed[0]["job_id"])["reused"]
    assert store.mark_cancel_requested(confirmed[0]["job_id"])
    with pytest.raises(ResearchConflictError, match="上限"):
        queue.retry(confirmed[0]["job_id"])


def test_mutated_dependency_never_reaches_worker(tmp_path, monkeypatch):
    store = BacktestJobStore(tmp_path)
    queue = PerformanceQueue(store)
    plan = _register(queue, tmp_path)
    job_id = queue.confirm([plan])[0]["job_id"]
    monkeypatch.setattr(backtest_jobs.settings, "data_dir", tmp_path)
    from app.backtest import worker

    def unexpected(*args, **kwargs):
        pytest.fail("changed dependency must be checked before calling the worker")

    monkeypatch.setattr(worker, "run_worker_task", unexpected)
    (Path(tmp_path) / "signal.json").write_text("changed")
    backtest_jobs._run_job(store.next_queued(), store)
    assert store.get(job_id)["state"] == "failed"
    assert "已变化" in store.get(job_id)["error"]
    assert store.read_result(job_id) is None


def test_published_report_opens_review_and_preserves_it_through_archive(tmp_path):
    from app.backtest.performance_selection import SelectionRules

    store = BacktestJobStore(tmp_path)
    queue = PerformanceQueue(store)
    raw_plan = _register(queue, tmp_path)
    raw_job = queue.confirm([raw_plan])[0]['job_id']
    locked = queue.locked_for_job(raw_job)
    plan = queue.register(locked['config'], baseline=locked['baseline'], versions=locked['versions'],
                          template=locked['template'], batch=locked['batch'], dependencies=locked['dependencies'],
                          rules=SelectionRules(10, 4, 0, 0, 0.01, 0.05))
    job = queue.confirm([plan])[0]['job_id']
    report = {'stats': {'mode': 'full', 'full_kind': 'candidate_execution', 'n_trades': 20, 'n_days': 5,
                        'avg_return': 0.012, 'median_return': 0.01, 'win_rate': 0.7,
                        'profit_factor': 2, 'avg_duration': 3}}
    result_path = store.write_result(job, report)
    with store.transaction(job) as data:
        data.update(state='succeeded', result_path=result_path)
    queue.screen_batch(job)
    queue.screen_batch(job)
    original, = queue.candidates()
    assert original['state'] == 'pending'
    queue.review(plan, 'reject')
    queue.review(plan, 'archive')
    queue.review(plan, 'restore')
    restored, = queue.candidates()
    assert restored['state'] == 'rejected'
    assert restored['evidence'] == original['evidence']
    assert store.read_result(job) == report
    with pytest.raises(ResearchConflictError, match='不允许'):
        queue.review(plan, 'reject')


def test_approval_preserves_and_after_reload_and_replays_separately(tmp_path, monkeypatch):
    from types import SimpleNamespace

    import polars as pl
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from app.api import performance_research
    from app.backtest import strategy as backtest
    from app.backtest.engine import BacktestEngine
    from app.backtest.performance_selection import SelectionRules
    from app.backtest.snapshot import SnapshotDailySource
    from app.backtest.worker import _decode_backtest_config
    from app.strategy import custom_signals
    from app.strategy.engine import StrategyEngine

    store = BacktestJobStore(tmp_path)
    queue = PerformanceQueue(store)
    dependencies = {}
    for name in ('a', 'b'):
        custom_signals.save_one(tmp_path, {'id': name, 'name': name, 'conditions': []})
        rel = f'user_data/custom_signals/{name}.json'
        dependencies[rel] = dependency_digest(tmp_path / rel)
    active = backtest.get_signal_dependencies()
    monkeypatch.setattr(backtest, 'get_signal_dependencies', lambda: {
        **active, 'csg_a': frozenset(), 'csg_b': frozenset(),
    })
    monkeypatch.setattr(SnapshotDailySource, 'open', lambda *a: SimpleNamespace(validate_config=lambda c: None))
    start = date(2024, 1, 1)
    report = {'stats': {'mode': 'full', 'full_kind': 'candidate_execution', 'n_trades': 20, 'n_days': 5,
                        'avg_return': 0.012, 'median_return': 0.01, 'win_rate': 0.7,
                        'profit_factor': 2, 'avg_duration': 3}}

    def register(columns, baselines=(), *, mean=0.012, batch="batch"):
        config = StrategyBacktestConfig(
            strategy_id='', symbols=['A', 'B'], start=start, end=start, mode='full',
            entry_fill='open_t+1', exit_fill='open_t+1', entry_signal_logic='and',
            holding_days=1, fees_pct=0.001, slippage_bps=2,
            snapshot=DailySnapshotRef(job_id='a' * 64, node_id='daily', snapshot_id='b' * 64),
            research_strategy={'entry_signals': columns, 'max_hold_days': 1, 'take_profit': 0.5},
        )
        key = queue.register(encode_backtest_config(config), baseline='v1', versions=dict.fromkeys(columns, '1'),
                             template='sell-v1', batch=batch, dependencies=dependencies, baselines=baselines,
                             rules=SelectionRules(10, 4, 0, 0, 0.01, 0.05))
        job = queue.confirm([key])[0]['job_id']
        path = store.write_result(job, {**report, 'stats': {**report['stats'], 'avg_return': mean}})
        with store.transaction(job) as data:
            data.update(state='succeeded', result_path=path)
        queue.screen_batch(job)
        return key, job, config

    single_a, job_a, _ = register(['csg_a'])
    single_b, job_b, _ = register(['csg_b'])
    key, job, research_config = register(['csg_a', 'csg_b'], (single_a, single_b))
    failed, _, _ = register(['csg_a'], mean=-0.01, batch='failed-batch')
    plans = {row['id']: row for row in queue.list()}
    assert plans[failed]['screening_evidence']['status'] == 'not_passed'
    assert any(not check['passed'] for check in plans[failed]['screening_evidence']['comparisons'])
    assert failed not in {candidate['id'] for candidate in queue.candidates()}
    comparison = plans[key]['comparison_plans']
    assert [ref['job_id'] for ref in comparison] == [job_a, job_b]
    assert [ref['versions'] for ref in comparison] == [{'csg_a': '1'}, {'csg_b': '1'}]
    assert plans[key]['screening_evidence']['status'] == 'passed'
    strategies = tmp_path / 'strategies' / 'custom'
    engine = StrategyEngine([strategies])
    app = FastAPI()
    app.include_router(performance_research.router)
    monkeypatch.setattr(backtest_jobs.settings, "data_dir", tmp_path)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.state.strategy_engine = engine
    monkeypatch.setattr(performance_research, 'get_store', lambda: store)
    monkeypatch.setattr(performance_research, 'admit_request', lambda *a: None)
    monkeypatch.setattr(performance_research, '_invalidate_strategy_runtime', lambda *a: None)
    client = TestClient(app)
    url = f'/api/performance-research/candidates/{key}/approve'
    assert client.post(url, json={}, headers={'Authorization': 'Bearer not-management'}).status_code == 403
    app.dependency_overrides[performance_research.require_management] = lambda: None
    assert client.post(url, json={'name': '测试', 'config': {}}).status_code == 422
    signal = tmp_path / 'user_data/custom_signals/b.json'
    original = signal.read_bytes()
    signal.write_text('{}')
    assert client.post(url, json={'name': '测试'}).status_code == 409
    assert list(strategies.glob('*.py')) == []
    signal.write_bytes(original)
    response = client.post(url, json={'name': '测试'})
    assert response.status_code == 200, response.text
    approved = response.json()
    assert client.post(url, json={'name': '不覆盖名称'}).json() == {**approved, 'reused': True}
    assert store.read_result(job) == report
    assert store.read_result(approved['job_id']) is None
    assert store.next_queued()['id'] == approved['job_id']
    assert store.recover_interrupted() == 1
    assert queue.retry(approved['job_id'])['reused']
    formal = queue.formal_for_job(approved['job_id'])
    assert formal['config'] == store.get(approved['job_id'])['config']
    from app.services.performance_catalog import PerformanceCatalog

    formal_check, = PerformanceCatalog(store).versions('strategy', approved['strategy_id'])
    assert formal['sequence'] == int(formal_check['version'])
    assert formal_check['assessment_job_id'] == approved['job_id']
    engine = StrategyEngine([strategies])
    definition = engine.get(approved['strategy_id'])
    assert definition.meta['name'] == '测试'
    assert definition.entry_signal_logic == 'and'
    assert definition.max_hold_days == 1
    assert definition.take_profit == 0.5

    from dataclasses import replace
    from datetime import timedelta

    panel = pl.DataFrame([
        {'symbol': symbol, 'name': symbol, 'date': start + timedelta(days=d),
         'open': 10.0 + d, 'high': 10.0 + d, 'low': 10.0 + d, 'close': 10.0 + d,
         'volume': 1, 'amount': 1000.0, 'signal_limit_up': False, 'signal_limit_down': False,
         'csg_a': d == 0, 'csg_b': d == 0 and symbol == 'A'}
        for symbol in ('A', 'B') for d in range(4)
    ])
    price_engine = BacktestEngine(repo=app.state.repo)
    price_engine.load_panel_for_backtest = lambda *a, **kw: panel
    service = backtest.StrategyBacktestService(price_engine, engine)
    original_result = service.run(replace(research_config, snapshot=None))
    formal_result = service.run(replace(_decode_backtest_config(formal['config']), snapshot=None,
                                        entry_signal_logic='or'))
    assert original_result.error is formal_result.error is None
    assert formal_result.stats['full_kind'] == 'candidate_execution'
    assert len(formal_result.trades) == 1
    assert formal_result.trades == original_result.trades

    url = f"/api/performance-research/versions/strategy/{approved['strategy_id']}"
    version, = client.get(url).json()['versions']
    assert version['assessment_status'] == 'queued'
    assert version['assessment_job_id'] == approved['job_id']
    assert version['baseline_version'] == 'v1'
    assert version['metrics'] is None

    # Edit while the earlier assessment is pending; its result must only attach to the old version.
    dependency = tmp_path / 'user_data/custom_signals/a.json'
    dependency.write_text('{"id":"a","name":"a","conditions":[{"left":"rsi_14","op":">","right":30}]}')
    client.get('/api/performance-research').raise_for_status()
    with store.transaction(approved['job_id']) as record:
        record['state'] = 'succeeded'
        record['metrics'] = backtest_jobs._extract_metrics({'stats': formal_result.stats}, formal=True)
    current, historical = client.get(url).json()['versions']
    assert current['current'] and current['assessment_status'] == 'insufficient_data' and current['metrics'] is None
    assert historical['version'] == version['version'] and not historical['current']
    assert historical['assessment_status'] == 'succeeded'
    assert historical['metrics']['n_trades'] == 1
    assert historical['metrics']['avg_return'] == formal_result.stats['avg_return']
    assert store.read_result(job) == report



def test_plan_producer_only_uses_same_baseline_passing_originals(tmp_path):
    from dataclasses import replace

    from app.backtest.performance_plans import SignalEvidence, prepare_strategy_plans
    from app.backtest.performance_selection import SelectionRules
    from app.backtest.worker import _decode_backtest_config

    store = BacktestJobStore(tmp_path)
    queue = PerformanceQueue(store)
    sample = _register(queue, tmp_path)
    job_id = queue.confirm([sample])[0]['job_id']
    locked = queue.locked_for_job(job_id)
    template = replace(_decode_backtest_config(locked['config']), research_strategy={
        'exit_signals': [], 'stop_loss': None, 'take_profit': None, 'max_hold_days': 3,
        'trailing_stop': None, 'trailing_take_profit_activate': None, 'trailing_take_profit_drawdown': None,
    })
    a = SignalEvidence('a', '1', 'v1', True, True, 'passed')
    b = replace(a, column='signal_b')
    inputs = [a, b, replace(a, column='signal_a'), replace(a, column='x', baseline='v0'),
              replace(a, column='y', original=False), replace(a, column='z', standard=False),
              replace(a, column='w', status='not_passed')]
    options = dict(config=template, baseline='v1', template='frozen', batch='generated',
                   dependencies=locked['dependencies'], rules=SelectionRules(10, 4, 0, 0, .01, .05),
                   max_signals=2, max_pairs=1)
    ids = prepare_strategy_plans(queue, inputs, **options)
    assert ids == prepare_strategy_plans(queue, list(reversed(inputs)), **options)
    assert len(ids) == 3
    assert len(store.list()) == 1  # generated plans remain unconfirmed
    a, b, pair = queue.confirm(ids)
    combo = queue.locked_for_job(pair['job_id'])
    assert combo['config']['research_strategy']['entry_signals'] == ['signal_a', 'signal_b']
    assert combo['config']['entry_signal_logic'] == 'and'
    assert combo['baselines'] == [a['id'], b['id']]


def test_local_research_plan_does_not_require_engine_snapshot(tmp_path):
    from app.backtest.performance_plans import SignalEvidence, prepare_strategy_plans
    from app.backtest.performance_selection import SelectionRules
    queue = PerformanceQueue(BacktestJobStore(tmp_path))
    path = tmp_path / 'facts.parquet'
    path.write_bytes(b'facts')
    config = StrategyBacktestConfig(
        strategy_id='', symbols=None, start=date(2024, 1, 1), end=date(2024, 3, 1),
        mode='full', entry_fill='open_t+1', exit_fill='open_t+1', snapshot=None,
        research_strategy={'exit_signals': [], 'stop_loss': None, 'take_profit': None,
                           'trailing_stop': None, 'trailing_take_profit_activate': None,
                           'trailing_take_profit_drawdown': None, 'max_hold_days': 5},
    )
    plans = prepare_strategy_plans(
        queue, [SignalEvidence('csg_a', '1', 'local:v1', False, True, 'passed')], config=config,
        baseline='local:v1', template='local-default', batch='local:v1',
        dependencies={'facts.parquet': dependency_digest(path)},
        rules=SelectionRules(1, 1, 0, 0, .01, .05), max_signals=1, max_pairs=0,
        local_inputs={"facts": "facts.parquet", "signals": {"csg_a": {"id": "a"}}},
    )
    assert len(plans) == 1


def test_research_attempt_failure_is_visible_and_screening_recovers_idempotently(tmp_path, monkeypatch):
    from app.backtest.performance_selection import SelectionRules
    from app.services import performance_queue as performance_queue_module

    store = BacktestJobStore(tmp_path)
    queue = PerformanceQueue(store)
    seed = _register(queue, tmp_path)
    seed_job = queue.confirm([seed])[0]["job_id"]
    locked = queue.locked_for_job(seed_job)
    plan = queue.register(
        locked["config"], baseline=locked["baseline"], versions=locked["versions"],
        template=locked["template"], batch=locked["batch"], dependencies=locked["dependencies"],
        rules=SelectionRules(1, 1, 0, 0, 0.01, 0.05),
    )
    job_id = queue.confirm([plan])[0]["job_id"]
    report = {"stats": {"mode": "full", "full_kind": "candidate_execution", "n_trades": 20,
                        "n_days": 5, "avg_return": 0.012, "median_return": 0.01,
                        "win_rate": 0.7, "profit_factor": 2, "avg_duration": 3}}
    result_path = store.write_result(job_id, report)
    with store.transaction(job_id) as data:
        data.update(state="succeeded", result_path=result_path, finished_at="2026-12-07T00:00:00+00:00")

    original = performance_queue_module.evaluate_candidate

    def fail_screening(*args, **kwargs):
        raise ValueError("筛选测试故障")

    monkeypatch.setattr(performance_queue_module, "evaluate_candidate", fail_screening)
    with pytest.raises(ValueError, match="筛选测试故障"):
        queue.screen_batch(job_id)
    item, = [value for value in queue.list() if value["id"] == plan]
    assert item["status"] == "succeeded"
    assert item["screening_error"] == "筛选测试故障"

    monkeypatch.setattr(performance_queue_module, "evaluate_candidate", original)
    assert queue.reconcile_screening() == 1
    assert queue.reconcile_screening() == 0
    candidate, = [value for value in queue.candidates() if value["id"] == plan]
    assert candidate["state"] == "pending"
    item, = [value for value in queue.list() if value["id"] == plan]
    assert item["screening_error"] is None
    with store.connection() as db:
        events = {row[0] for row in db.execute(
            "SELECT event FROM performance_attempts WHERE plan_id=?", (plan,),
        )}
    assert {"screening_failed", "screened"} <= events


def test_research_terminal_failure_reason_is_visible_and_retried(tmp_path):
    store = BacktestJobStore(tmp_path)
    queue = PerformanceQueue(store)
    plan = _register(queue, tmp_path)
    job_id = queue.confirm([plan])[0]["job_id"]
    with store.transaction(job_id) as data:
        data.update(state="failed", error="测试失败原因", finished_at="2026-12-07T00:00:00+00:00")

    assert queue.reconcile_terminal_outcomes() == 1
    item, = [value for value in queue.list() if value["id"] == plan]
    assert item["status"] == "failed"
    assert item["error"] == "测试失败原因"
    with store.connection() as db:
        events = db.execute(
            "SELECT event,error FROM performance_attempts WHERE plan_id=?", (plan,),
        ).fetchall()
    assert ("failed", "测试失败原因") in events
    batch, = queue.batches()
    assert batch["plans_total"] == 1
    assert batch["failed"] == 1
    assert batch["failure_sample"] == "测试失败原因"

    assert queue.retry(job_id)["status"] == "queued"
    assert queue.list()[0]["status"] == "queued"
    batch, = queue.batches()
    assert batch["queued"] == 1
    assert batch["failed"] == 0
