from __future__ import annotations

from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.backtest.performance_selection import is_full_candidate_report
from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService
from app.services.backtest_job_store import STRATEGY_ASSESSMENT_KEY_PREFIX, BacktestJobStore
from app.services.performance_catalog import PerformanceCatalog
from app.services.performance_queue import ResearchConflictError
from app.services.performance_strategy_jobs import (
    PerformanceStrategyJobs,
    strategy_assessment_unavailable_reason,
)
from app.strategy.engine import StrategyEngine


SEEDS = Path(__file__).resolve().parents[1] / "app" / "strategy" / "seeds"


class _ExplodingPanelEngine:
    """策略初检必须在读取行情前阻止 scaled 策略。"""

    def __init__(self, data_dir: Path) -> None:
        self.repo = SimpleNamespace(store=SimpleNamespace(data_dir=data_dir))
        self.load_panel_calls = 0

    def load_panel(self, *args, **kwargs):
        self.load_panel_calls += 1
        raise AssertionError("不支持策略初检时不应读取行情")


@pytest.mark.parametrize("strategy_id", ["turtle_channel", "grid_trading"])
def test_scaled_strategy_assessment_fails_before_loading_panel(tmp_path, strategy_id):
    engine = StrategyEngine(strategy_dirs=[SEEDS])
    panel_engine = _ExplodingPanelEngine(tmp_path)
    service = StrategyBacktestService(panel_engine, engine)
    config = StrategyBacktestConfig(
        strategy_id=strategy_id,
        symbols=None,
        start=date(2025, 9, 1),
        end=date(2026, 12, 7),
        mode="full",
    )

    for result in (
        service.run(config, strategy_assessment=True),
        service.run_with_evidence(config, strategy_assessment=True),
    ):
        assert result.error
        assert "分批账本" in result.error
        assert "暂不支持策略初检" in result.error
        assert not is_full_candidate_report(result.stats)
    assert panel_engine.load_panel_calls == 0


def test_scaled_assessment_reason_only_applies_to_scaled_meta():
    assert "分批账本" in strategy_assessment_unavailable_reason(
        {"id": "turtle_channel", "name": "海龟通道", "scaled_execution": "turtle"}
    )
    assert "分批账本" in strategy_assessment_unavailable_reason(
        {"id": "grid_trading", "name": "网格交易", "scaled_execution": "grid"}
    )
    assert strategy_assessment_unavailable_reason({"id": "normal", "name": "普通"}) is None
    assert strategy_assessment_unavailable_reason({}) is None


def test_manual_strategy_assessment_rejects_scaled_with_clear_reason(tmp_path):
    from app.api.performance_research import _assess_entry

    store = BacktestJobStore(tmp_path)
    entry = (
        "strategy", "turtle_channel", "海龟通道", True,
        {"meta": {"id": "turtle_channel", "name": "海龟通道", "scaled_execution": "turtle"}},
    )
    with pytest.raises(ResearchConflictError, match="分批账本.*暂不支持策略初检"):
        _assess_entry("strategy", "turtle_channel", entry, store, None)
    with store.connection() as db:
        assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_automatic_strategy_assessment_skips_scaled_without_dispatching(tmp_path):
    store = BacktestJobStore(tmp_path)
    jobs = PerformanceStrategyJobs(store)
    objects = [
        ("strategy", "turtle_channel", "海龟通道", True, {
            "source": "v1",
            "meta": {"id": "turtle_channel", "name": "海龟通道", "scaled_execution": "turtle"},
            "overrides": {}, "signals": {},
        }),
        ("strategy", "grid_trading", "网格交易", True, {
            "source": "v1",
            "meta": {"id": "grid_trading", "name": "网格交易", "scaled_execution": "grid"},
            "overrides": {}, "signals": {},
        }),
    ]
    dispatched = jobs.reconcile(
        objects, earliest=date(2021, 1, 1), latest=date(2025, 12, 31),
        data_revisions={"daily": "rev"},
    )
    assert dispatched == 0
    rows = {row["id"]: row for row in PerformanceCatalog(store).list_current()}
    assert rows["turtle_channel"]["assessment_job_id"] is None
    assert rows["grid_trading"]["assessment_job_id"] is None
    assert "分批账本" in rows["turtle_channel"]["assessment_reason"]
    assert "分批账本" in rows["grid_trading"]["assessment_reason"]


def test_local_and_remote_assessment_end_paths_report_same_scaled_error(tmp_path, monkeypatch):
    from app.api import backtest_jobs
    from app.services.remote_jobs import finalize_remote_job

    reason = strategy_assessment_unavailable_reason(
        {"id": "turtle_channel", "name": "海龟通道", "scaled_execution": "turtle"}
    )
    assert reason is not None
    monkeypatch.setattr(backtest_jobs.settings, "data_dir", tmp_path)
    config = {
        "strategy_id": "turtle_channel", "start": "2025-09-01", "end": "2026-12-07",
        "mode": "full", "matching": "open_t+1", "symbols": None,
    }

    # 本地收尾：worker 提前返回明确错误，任务直接失败并保留该提示。
    store = BacktestJobStore(tmp_path)
    local_job = store.create(
        request_key=STRATEGY_ASSESSMENT_KEY_PREFIX + "1:local",
        kind="strategy", config=config, data_revisions={}, dispatch="local",
    )
    monkeypatch.setattr("app.backtest.worker.make_worker_task", lambda *args, **kwargs: {"kind": "backtest"})
    monkeypatch.setattr("app.backtest.worker.run_worker_task", lambda *args, **kwargs: {"error": reason})
    backtest_jobs._run_job(store.get(local_job["id"]), store)
    local_done = store.get(local_job["id"])
    assert local_done["state"] == "failed"
    assert local_done["error"] == reason

    # 远程收尾：worker 回传同一个 error，任务失败结果保持一致。
    node = store.create_worker_node(
        name="pc", token_hash="h", app_version="1", protocol_version="1", platform="linux",
    )
    store.approve_worker_node(node["id"])
    remote_job = store.create(
        request_key=STRATEGY_ASSESSMENT_KEY_PREFIX + "2:remote",
        kind="strategy", config=config, data_revisions={}, dispatch="remote",
    )
    store.claim_worker_task(node_id=node["id"])
    remote_done = finalize_remote_job(
        store, store.get(remote_job["id"]), success=True, result={"error": reason},
    )
    assert remote_done["state"] == "failed"
    assert remote_done["error"] == reason
    assert remote_done["error"] == local_done["error"]


def test_remote_finalize_keeps_strict_full_report_contract(tmp_path):
    from app.services.remote_jobs import finalize_remote_job

    store = BacktestJobStore(tmp_path)
    node = store.create_worker_node(
        name="pc", token_hash="h2", app_version="1", protocol_version="1", platform="linux",
    )
    store.approve_worker_node(node["id"])
    job = store.create(
        request_key=STRATEGY_ASSESSMENT_KEY_PREFIX + "3:contract",
        kind="strategy",
        config={
            "strategy_id": "turtle_channel", "start": "2025-09-01", "end": "2026-12-07",
            "mode": "full", "matching": "open_t+1", "symbols": None,
        },
        data_revisions={}, dispatch="remote",
    )
    store.claim_worker_task(node_id=node["id"])
    # scaled 组合账本报告没有 mode/full_kind，服务端校验仍必须拒绝，不能放宽。
    updated = finalize_remote_job(
        store, store.get(job["id"]), success=True,
        result={"stats": {"n_trades": 792, "total_return": -0.0845}},
    )
    assert updated["state"] == "failed"
    assert updated["error"] == "策略初检未返回全量独立执行报告"
