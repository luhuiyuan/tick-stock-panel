import json
from datetime import date

import pytest


@pytest.fixture(autouse=True)
def _local_strategy_backtest_default(monkeypatch):
    """历史用例假定本机策略回测开启；远程派发用例在测试内显式关闭。"""
    from app.services import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_strategy_enabled", lambda: True)

from app.services.backtest_job_store import BacktestJobStore
from app.services.performance_catalog import PerformanceCatalog
from app.services.performance_strategy_jobs import (
    STRATEGY_ASSESSMENT_NOTICE,
    PerformanceStrategyJobs,
    strategy_assessment_sequence,
)


def _strategy(object_id="demo", *, name="Demo", source="v1", daily=True):
    return ("strategy", object_id, name, daily, {"source": source, "meta": {}, "overrides": {}, "signals": {}})


def test_daily_strategy_version_is_dispatched_once_as_full_research(tmp_path, monkeypatch):
    store = BacktestJobStore(tmp_path)
    jobs = PerformanceStrategyJobs(store)
    objects = [_strategy()]
    monkeypatch.setattr("app.backtest.worker.encode_backtest_config", lambda config: {
        "strategy_id": config.strategy_id,
        "start": config.start.isoformat(),
        "end": config.end.isoformat(),
        "mode": config.mode,
        "matching": config.matching,
        "symbols": config.symbols,
    })

    count = jobs.reconcile(
        objects,
        earliest=date(2020, 1, 1),
        latest=date(2025, 12, 31),
        data_revisions={"daily": "revision-1"},
    )
    assert count == 1
    assert jobs.reconcile(
        objects,
        earliest=date(2020, 1, 1),
        latest=date(2025, 12, 31),
        data_revisions={"daily": "revision-1"},
    ) == 0

    row = PerformanceCatalog(store).list_current()[0]
    task = store.get(row["assessment_job_id"])
    assert task["config"]["mode"] == "full"
    assert task["config"]["matching"] == "open_t+1"
    assert row["assessment_status"] == "queued"
    assert row["research_only"] is True
    assert row["assessment_reason"] == STRATEGY_ASSESSMENT_NOTICE
    assert strategy_assessment_sequence(task["request_key"]) == int(row["version"])


def test_no_daily_data_is_visible_then_dispatches_when_data_arrives(tmp_path, monkeypatch):
    store = BacktestJobStore(tmp_path)
    jobs = PerformanceStrategyJobs(store)
    objects = [_strategy()]
    assert jobs.reconcile(objects, earliest=None, latest=None) == 0
    row = PerformanceCatalog(store).list_current()[0]
    assert row["assessment_status"] == "insufficient_data"
    assert "没有可用的本机日线" in row["assessment_reason"]

    monkeypatch.setattr("app.backtest.worker.encode_backtest_config", lambda config: {
        "strategy_id": config.strategy_id,
        "start": config.start.isoformat(),
        "end": config.end.isoformat(),
        "mode": config.mode,
    })
    assert jobs.reconcile(
        objects,
        earliest=date(2020, 1, 1),
        latest=date(2025, 1, 1),
        data_revisions={"daily": "rev"},
    ) == 1
    assert PerformanceCatalog(store).list_current()[0]["assessment_status"] == "queued"


def test_minute_strategies_are_not_automatically_dispatched(tmp_path):
    store = BacktestJobStore(tmp_path)
    objects = [_strategy(daily=False)]
    assert PerformanceStrategyJobs(store).reconcile(
        objects,
        earliest=date(2020, 1, 1),
        latest=date(2025, 1, 1),
    ) == 0
    row = PerformanceCatalog(store).list_current()[0]
    assert row["assessment_status"] == "manual_only"
    assert row["assessment_job_id"] is None


def test_assessment_key_parses_retries(tmp_path):
    assert strategy_assessment_sequence("performance-strategy-assessment:42:retry:123") == 42
    assert strategy_assessment_sequence("unrelated") is None


def test_corrected_daily_data_rechecks_same_window_and_retains_evidence(tmp_path):
    store = BacktestJobStore(tmp_path, max_jobs=1)
    jobs = PerformanceStrategyJobs(store)
    objects = [_strategy()]
    window = {"earliest": date(2021, 1, 1), "latest": date(2025, 12, 31)}
    assert jobs.reconcile(objects, **window, data_revisions={"stock": "old"}) == 1
    first = store.next_queued()
    report_path = store.write_result(first["id"], {"stats": {}})
    with store.transaction(first["id"]) as data:
        data.update(state="succeeded", result_path=report_path)
    assert jobs.reconcile(objects, **{**window, "latest": date(2026, 1, 5)},
                          data_revisions={"stock": "old"}) == 0
    assert jobs.reconcile(objects, **{**window, "latest": date(2026, 1, 5)},
                          data_revisions={"stock": "corrected"}) == 1
    assert jobs.reconcile(objects, **window, data_revisions={"stock": "corrected"}) == 0

    current, = PerformanceCatalog(store).list_current()
    second = store.get(current["assessment_job_id"])
    assert first["id"] != second["id"]
    assert first["config"] == second["config"]
    assert strategy_assessment_sequence(second["request_key"]) == int(current["version"])
    assert store.recover_interrupted() == 0
    store.cleanup()
    assert store.read_result(first["id"]) == {"stats": {}}
    assert store.next_queued()["id"] == second["id"]


def test_automatic_strategy_backlog_is_bounded_and_prioritized(tmp_path):
    store = BacktestJobStore(tmp_path)
    jobs = PerformanceStrategyJobs(store)
    manual = store.create(request_key="manual", kind="strategy", config={})
    objects = [_strategy("old"), _strategy("new")]
    window = {"earliest": date(2021, 1, 1), "latest": date(2025, 12, 31)}
    assert jobs.reconcile(objects, **window, limit=1) == 1
    assert jobs.reconcile(objects, **window, limit=1) == 0
    claimed = store.next_queued()
    assert claimed["config"]["strategy_id"] == "new"
    assert store.get(manual["id"])["state"] == "queued"


def _stub_encode(monkeypatch):
    monkeypatch.setattr("app.backtest.worker.encode_backtest_config", lambda config: {
        "strategy_id": config.strategy_id,
        "start": config.start.isoformat(),
        "end": config.end.isoformat(),
        "mode": config.mode,
        "matching": config.matching,
        "symbols": config.symbols,
    })


def _dispatch_one(tmp_path, monkeypatch, revisions):
    store = BacktestJobStore(tmp_path)
    jobs = PerformanceStrategyJobs(store)
    _stub_encode(monkeypatch)
    assert jobs.reconcile(
        [_strategy()],
        earliest=date(2021, 1, 1),
        latest=date(2025, 12, 31),
        data_revisions=revisions,
    ) == 1
    return store, jobs, store.next_queued()


def test_succeeded_strategy_assessment_can_be_rerun_repeatedly(tmp_path, monkeypatch):
    revisions = {"daily": "rev-1"}
    store, jobs, first = _dispatch_one(tmp_path, monkeypatch, revisions)
    with store.transaction(first["id"]) as data:
        data.update(state="succeeded")

    rerun = jobs.retry(first["id"], data_revisions=revisions)
    assert rerun["reused"] is False and rerun["status"] == "queued"
    assert rerun["job_id"] != first["id"]
    assert store.get(first["id"])["state"] == "succeeded"
    rerun_job = store.get(rerun["job_id"])
    assert ":rerun:" in rerun_job["request_key"]
    assert rerun_job["config"] == first["config"]
    assert PerformanceCatalog(store).list_current()[0]["assessment_job_id"] == rerun["job_id"]

    with store.transaction(rerun["job_id"]) as data:
        data.update(state="succeeded")
    again = jobs.retry(rerun["job_id"], data_revisions=revisions)
    assert again["job_id"] not in {first["id"], rerun["job_id"]}
    assert PerformanceCatalog(store).list_current()[0]["assessment_job_id"] == again["job_id"]


def test_failed_strategy_assessment_can_be_retried_repeatedly(tmp_path, monkeypatch):
    revisions = {"daily": "rev-1"}
    store, jobs, first = _dispatch_one(tmp_path, monkeypatch, revisions)
    with store.transaction(first["id"]) as data:
        data.update(state="failed")

    retried = jobs.retry(first["id"], data_revisions=revisions)
    retried_job = store.get(retried["job_id"])
    assert ":retry:" in retried_job["request_key"]
    with store.transaction(retried["job_id"]) as data:
        data.update(state="failed")

    again = jobs.retry(retried["job_id"], data_revisions=revisions)
    assert again["job_id"] != retried["job_id"]
    assert again["status"] == "queued"
    again_job = store.get(again["job_id"])
    assert ":retry:" in again_job["request_key"]
    assert again_job["config"] == retried_job["config"]
    assert PerformanceCatalog(store).list_current()[0]["assessment_job_id"] == again["job_id"]


def test_running_strategy_assessment_still_rejects_retry(tmp_path, monkeypatch):
    revisions = {"daily": "rev-1"}
    store, jobs, first = _dispatch_one(tmp_path, monkeypatch, revisions)
    with pytest.raises(ValueError, match="任务正在运行"):
        jobs.retry(first["id"], data_revisions=revisions)


def test_published_strategy_uses_original_rules_and_keeps_previous_report(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from app.backtest.strategy import StrategyBacktestConfig
    from app.services.engine_jobs.daily_snapshot import DailySnapshotRef
    from app.services.formal_performance_plans import dependency_digest

    store = BacktestJobStore(tmp_path)
    jobs = PerformanceStrategyJobs(store)
    catalog = PerformanceCatalog(store)
    objects = [_strategy()]
    window = {"earliest": date(2021, 1, 1), "latest": date(2025, 12, 31)}
    assert jobs.reconcile(objects, **window) == 1
    local = store.next_queued()
    result_path = store.write_result(local['id'], {'stats': {}})
    with store.transaction(local['id']) as data:
        data.update(state='succeeded', result_path=result_path)
    row, = catalog.list_current()
    dep = tmp_path / 'frozen-input'
    dep.write_text('published')
    frozen = StrategyBacktestConfig(
        strategy_id='demo', symbols=None, start=date(2023, 1, 3), end=date(2024, 12, 31), mode='full',
        snapshot=DailySnapshotRef(job_id='a' * 64, node_id='daily', snapshot_id='b' * 64), fees_pct=.001,
    )
    formal = {'demo': (row['fingerprint'], frozen, {'dependencies': {dep.name: dependency_digest(dep)}})}
    monkeypatch.setattr('app.backtest.snapshot.SnapshotDailySource.open',
                        lambda *_: SimpleNamespace(validate_config=lambda _: None))
    dep.write_text('changed')
    assert jobs.reconcile(objects, **window, formal_inputs=formal) == 0
    assert catalog.list_current()[0]['research_only'] is True
    dep.write_text('published')
    assert jobs.reconcile(objects, earliest=None, latest=None, formal_inputs=formal) == 1
    current, = catalog.list_current()
    job = store.next_queued()
    assert current['version'] == row['version']
    assert current['assessment_job_id'] == job['id']
    assert not current['research_only']
    assert job['config']['strategy_id'] == 'demo'
    assert job['config']['research_strategy'] is None
    assert job['config']['fees_pct'] == .001
    assert job['data_revisions'] == {}
    assert store.read_result(local['id']) == {'stats': {}}


def test_worker_definition_check_distinguishes_missing_and_changed(tmp_path, monkeypatch):
    from app.services import performance_catalog
    from app.services.performance_strategy_jobs import verify_strategy_definition

    class _Engine:
        def __init__(self, ids):
            self.ids = ids

        def has(self, strategy_id):
            return strategy_id in self.ids

    monkeypatch.setattr(
        performance_catalog, "strategy_definition_version",
        lambda data_dir, engine, strategy_id: "fp-current",
    )
    assert verify_strategy_definition(tmp_path, _Engine({"demo"}), "demo", "fp-current") is None
    assert "缺少策略定义" in verify_strategy_definition(tmp_path, _Engine(set()), "demo", "fp-current")
    changed = verify_strategy_definition(tmp_path, _Engine({"demo"}), "demo", "fp-other")
    assert "策略版本已变化" in changed
    assert "云端期望指纹 fp-other" in changed and "本机实际 fp-current" in changed


def test_strategy_source_digest_is_stable_across_python_ast_versions(tmp_path):
    """3.12+ 的 FunctionDef/ClassDef 多了 type_params，不能改变策略源码指纹。"""
    import ast

    from app.services.performance_catalog import _ast_dump, _source

    path = tmp_path / "demo.py"
    path.write_text(
        "META = {'id': 'demo', 'name': 'Demo', 'description': 'x', 'tags': ['t']}\n\n"
        "class Runner:\n"
        "    def run(self, x):\n"
        "        return x + 1\n\n"
        "def helper(value):\n"
        "    return value * 2\n",
        encoding="utf-8",
    )
    # 与 CPython 3.11 的 ast.dump 口径锁定的固定值；3.12+ 也必须算出同一值。
    assert _source(path) == "7ebc3b5b85971dd51d50e268abe8f301a0e331d83baeda818cc6c4bd2fa3fc25"

    baseline = _ast_dump(ast.parse(path.read_bytes()))
    bases = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    saved = {cls: cls._fields for cls in bases}
    try:
        # 模拟 Python 3.12：节点字段表新增 type_params，实例上默认空列表。
        for cls in bases:
            cls._fields = (*cls._fields, "type_params")
        tree = ast.parse(path.read_bytes())
        for node in ast.walk(tree):
            if isinstance(node, bases):
                node.type_params = []
        assert _ast_dump(tree) == baseline
    finally:
        for cls, fields in saved.items():
            cls._fields = fields


def test_strategy_version_current_tracks_catalog_changes(tmp_path):
    from app.services.performance_strategy_jobs import strategy_version_is_current

    store = BacktestJobStore(tmp_path)
    catalog = PerformanceCatalog(store)
    catalog.reconcile([_strategy(source="v1")], kind="strategy")
    first = catalog.list_current()[0]
    assert strategy_version_is_current(tmp_path, int(first["version"]))
    catalog.reconcile([_strategy(source="v2")], kind="strategy")
    assert not strategy_version_is_current(tmp_path, int(first["version"]))


def test_formal_initial_check_rejects_changed_dependencies_before_worker(tmp_path, monkeypatch):
    from app.api import backtest_jobs
    from app.services.backtest_job_store import STRATEGY_ASSESSMENT_KEY_PREFIX

    monkeypatch.setattr(backtest_jobs.settings, 'data_dir', tmp_path)
    monkeypatch.setattr('app.backtest.worker.run_worker_task',
                        lambda *args: (_ for _ in ()).throw(AssertionError('must not call worker')))
    store = BacktestJobStore(tmp_path)
    job = store.create(request_key=STRATEGY_ASSESSMENT_KEY_PREFIX + '1:frozen', kind='strategy',
                       config={'formal_assessment': {'dependencies': {'missing': 'a' * 64}}})
    backtest_jobs._run_job(store.next_queued(), store)
    failed = store.get(job['id'])
    assert failed['state'] == 'failed'
    assert '不可读取' in failed['error']
    assert not failed['result_path']


def test_cancelled_assessment_falls_back_to_latest_default_backtest(tmp_path, monkeypatch):
    store = BacktestJobStore(tmp_path)
    jobs = PerformanceStrategyJobs(store)
    monkeypatch.setattr("app.backtest.worker.encode_backtest_config", lambda config: {
        "strategy_id": config.strategy_id,
        "start": config.start.isoformat(),
        "end": config.end.isoformat(),
        "params": None,
        "overrides": None,
    })
    assert jobs.reconcile([_strategy()], earliest=date(2020, 1, 1), latest=date(2025, 12, 31),
                          data_revisions={"stock": "r1"}) == 1
    assessment = store.next_queued()
    with store.transaction(assessment["id"]) as data:
        data.update(state="cancelled", error="任务已取消")
    manual = store.create(request_key="bt_demo", kind="strategy", dispatch="local", config={
        "strategy_id": "demo", "start": "2026-01-01", "end": "2026-12-07",
        "params": None, "overrides": None,
    })
    with store.transaction(manual["id"]) as data:
        data.update(state="succeeded", metrics={
            "sharpe": -0.6, "total_return": -0.288, "n_trades": 965, "win_rate": 0.343,
            "avg_return": -0.0026, "median_return": -0.0513, "profit_factor": 1.78,
            "avg_duration": 2.0, "n_days": 218,
        }, finished_at="2026-12-27T05:38:30+00:00")
    # 带参数的调参回测不参与指标回退。
    tuned = store.create(request_key="bt_tuned", kind="strategy", dispatch="local", config={
        "strategy_id": "demo", "start": "2026-01-01", "end": "2026-12-07",
        "params": {"fast": 5}, "overrides": None,
    })
    with store.transaction(tuned["id"]) as data:
        data.update(state="succeeded", metrics={"sharpe": 9.9},
                    finished_at="2026-12-27T06:00:00+00:00")

    row, = PerformanceCatalog(store).list_current()
    assert row["assessment_status"] == "cancelled"
    assert row["metrics_source"] == "latest_backtest"
    assert row["metrics"]["sharpe"] == -0.6
    # 逐笔统计也随回退展示, 列表策略列不再全是占位符。
    assert row["metrics"]["avg_return"] == -0.0026
    assert row["metrics"]["median_return"] == -0.0513
    assert row["metrics"]["profit_factor"] == 1.78
    assert row["metrics"]["n_days"] == 218
    assert row["metrics"]["avg_duration"] == 2.0
    assert row["metrics_window"] == {"start": "2026-01-01", "end": "2026-12-07"}
    assert row["metrics_job_id"] == manual["id"]


def test_etf_only_strategy_assessment_uses_etf_and_does_not_reuse_stock_config(tmp_path, monkeypatch):
    from app.backtest.strategy import StrategyBacktestConfig
    from app.backtest.worker import encode_backtest_config
    from app.services.performance_strategy_jobs import strategy_assessment_asset_type

    assert strategy_assessment_asset_type({"asset_types": ["etf"]}) == "etf"
    assert strategy_assessment_asset_type({"asset_types": ["stock", "etf"]}) == "stock"
    assert strategy_assessment_asset_type({}) == "stock"

    store = BacktestJobStore(tmp_path)
    catalog = PerformanceCatalog(store)
    jobs = PerformanceStrategyJobs(store)
    monkeypatch.setattr("app.backtest.worker.encode_backtest_config", encode_backtest_config)
    etf_meta = {
        "source": "v1", "meta": {"asset_types": ["etf"]},
        "overrides": {}, "signals": {},
    }
    objects = [("strategy", "p230", "P230", True, etf_meta)]
    catalog.reconcile(objects, kind="strategy")
    row, = catalog.list_current()
    # 模拟旧代码已经为同一版本登记过股票配置的失败任务。
    old_config = encode_backtest_config(StrategyBacktestConfig(
        strategy_id="p230", symbols=None, start=date(2022, 12, 31), end=date(2025, 12, 31),
        matching="open_t+1", mode="full", price_basis="qfq", asset_type="stock",
    ))
    old = store.create(request_key="legacy-stock", kind="strategy", config=old_config)
    with store.connection() as db:
        db.execute("UPDATE jobs SET state='failed' WHERE id=?", (old["id"],))
        db.execute("""UPDATE performance_versions SET check_job_id=?, check_baseline='legacy-stock'
            WHERE sequence=?""", (old["id"], row["version"]))
        db.commit()

    assert jobs.reconcile(
        objects,
        earliest=date(2021, 1, 1),
        latest=date(2025, 12, 31),
        data_revisions={"stock": "r1", "etf": "r1"},
    ) == 1
    current = store.next_queued()
    assert current["id"] != old["id"]
    assert current["config"]["asset_type"] == "etf"


def test_manual_etf_strategy_assessment_creates_etf_job_and_replaces_stock_window(tmp_path):
    from app.backtest.strategy import StrategyBacktestConfig
    from app.backtest.worker import encode_backtest_config

    store = BacktestJobStore(tmp_path)
    payload = {
        "source": "v1", "meta": {"asset_types": ["etf"]},
        "overrides": {}, "signals": {},
    }
    PerformanceCatalog(store).reconcile(
        [("strategy", "p230", "P230", True, payload)], kind="strategy",
    )
    jobs = PerformanceStrategyJobs(store)
    kwargs = {
        "earliest": date(2020, 1, 1), "latest": date(2025, 12, 31),
        "data_revisions": {"stock": "r1", "etf": "r1"},
        "asset_type": "etf",
    }
    first = jobs.assess("p230", **kwargs)
    job = store.get(first["job_id"])
    assert job["config"]["asset_type"] == "etf"

    # 旧版本已生成股票配置时，手动初检必须改成 ETF 配置而不是复用错误配置。
    row, = PerformanceCatalog(store).list_current()
    old_config = encode_backtest_config(StrategyBacktestConfig(
        strategy_id="p230", symbols=None, start=date(2020, 1, 1), end=date(2025, 12, 31),
        matching="open_t+1", mode="full", price_basis="qfq", asset_type="stock",
    ))
    with store.connection() as db:
        db.execute("UPDATE jobs SET state='failed', config=? WHERE id=?",
                   (json.dumps(old_config), first["job_id"]))
        db.execute("UPDATE performance_versions SET check_baseline='legacy-stock' WHERE sequence=?",
                   (row["version"],))
        db.commit()

    second = jobs.assess("p230", **kwargs)
    assert second["reused"] is False and second["job_id"] != first["job_id"]
    retried = store.get(second["job_id"])
    assert retried["config"]["asset_type"] == "etf"
