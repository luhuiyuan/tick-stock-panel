"""远程 worker 任务包构建与结果收尾（服务端侧）。

所有任务类型都可以派发到远程 worker：claim 时在云端把任务配置编码成
worker 可执行的 ``task``；worker 回传结果后，在云端完成指标提取、结果归档、
档案回写、研究筛选等收尾动作，保证与本机执行路径一致。
"""
from __future__ import annotations

import logging
import uuid
from pathlib import Path
from typing import Any

from app.services.backtest_job_store import (
    AGENT_RESEARCH_KIND,
    FORMAL_KEY_PREFIX,
    MCP_RESEARCH_KIND,
    RESEARCH_KEY_PREFIX,
    SIGNAL_JOB_KINDS,
    STRATEGY_ASSESSMENT_KEY_PREFIX,
    BacktestJobStore,
)
from app.services.remote_dispatch import FORMAL_INPUT

logger = logging.getLogger(__name__)


def _verify_context(store: BacktestJobStore, job: dict[str, Any]) -> dict[str, Any]:
    """校验研究冻结输入并返回本次执行所需的上下文。"""
    from app.services.performance_queue import PerformanceQueue, ResearchConflictError, verify_dependencies
    from app.services.performance_strategy_jobs import strategy_assessment_sequence

    data_dir = Path(store.root.parent)
    kind = job["kind"]
    job_id = job["id"]
    request_key = job["request_key"]
    config = dict(job.get("config") or {})
    assessment_sequence = strategy_assessment_sequence(request_key)
    initial_check = config.pop(FORMAL_INPUT, None) if assessment_sequence is not None else None
    if initial_check is not None:
        from app.services.formal_performance_plans import verify_initial_check_dependencies

        verify_initial_check_dependencies(data_dir, initial_check)
    locked = None
    formal = request_key.startswith(FORMAL_KEY_PREFIX)
    if request_key.startswith(RESEARCH_KEY_PREFIX) and kind not in SIGNAL_JOB_KINDS:
        queue = PerformanceQueue(store)
        locked = queue.formal_for_job(job_id) if formal else queue.locked_for_job(job_id)
        if config != locked["config"]:
            raise ResearchConflictError("任务输入与已确认研究计划不一致")
        verify_dependencies(data_dir, locked["dependencies"])
    return {
        "config": config,
        "assessment_sequence": assessment_sequence,
        "initial_check": initial_check,
        "locked": locked,
        "formal": formal,
    }


def _research_evidence_pins() -> dict[str, Any] | None:
    from app.config import settings

    if not settings.research_calendar_version:
        return None
    path = Path(settings.research_membership_file)
    return {
        "calendar_version": settings.research_calendar_version,
        "calendar_sha256": settings.research_calendar_sha256,
        "membership_file": str(path) if path.is_absolute() else None,
        "membership_sha256": settings.research_membership_sha256,
    }


def build_claim_task(store: BacktestJobStore, job: dict[str, Any]) -> dict[str, Any]:
    """把云端任务转换成远程 worker 可执行的任务包。"""
    from app.api.backtest_jobs import _rebuild_config
    from app.backtest.worker import make_worker_task
    from app.config import settings

    data_dir = Path(store.root.parent)
    kind = job["kind"]
    job_id = job["id"]
    if kind == AGENT_RESEARCH_KIND:
        task: dict[str, Any] = {
            "kind": AGENT_RESEARCH_KIND,
            "data_dir": str(data_dir.resolve()),
            "job_id": job_id,
            "research_config": job["config"],
            "timeout_seconds": settings.research_timeout_seconds,
        }
        pins = _research_evidence_pins()
        if pins is not None:
            task["evidence_pins"] = pins
        return task
    ctx = _verify_context(store, job)
    config = ctx["config"]
    worker_kind = "backtest" if kind in ("strategy", MCP_RESEARCH_KIND) else kind
    source_kind = "strategy" if kind == MCP_RESEARCH_KIND else kind
    worker_config = config["backtest"] if kind == MCP_RESEARCH_KIND else config
    task = make_worker_task(
        worker_kind,
        data_dir,
        worker_config if kind in SIGNAL_JOB_KINDS else _rebuild_config(source_kind, worker_config),
    )
    if ctx["assessment_sequence"] is not None or ctx["formal"]:
        sequence = (
            ctx["assessment_sequence"] if ctx["assessment_sequence"] is not None
            else ctx["locked"]["sequence"]
        )
        task["performance_strategy_version"] = sequence
        from app.services.performance_strategy_jobs import strategy_version_fingerprint

        fingerprint = strategy_version_fingerprint(data_dir, int(sequence))
        if fingerprint:
            # 跨机器时 worker 的本地版本序号与云端数据库不同，按定义指纹校验。
            task["performance_strategy_fingerprint"] = fingerprint
    if ctx["locked"] is not None and "local_inputs" in ctx["locked"]:
        task["local_research"] = ctx["locked"]
    return task


def _terminal_bookkeeping(store: BacktestJobStore, job: dict[str, Any]) -> None:
    if job["request_key"].startswith(RESEARCH_KEY_PREFIX):
        try:
            from app.services.performance_queue import PerformanceQueue

            PerformanceQueue(store).record_terminal_outcome(job["id"])
        except Exception:
            logger.exception("研究任务终态记录失败: %s", job["id"])


def _finish_failed(
    store: BacktestJobStore, job: dict[str, Any], error: str, data_revision: str | None,
) -> dict[str, Any] | None:
    from app.api.backtest_jobs import _persist_profile

    store.signal_detail_path(job["id"]).unlink(missing_ok=True)
    updated = store.complete_worker_task(
        job["id"], job["worker_id"], result_path=None, metrics={}, state="failed",
        error=error, data_revision=data_revision,
    )
    if updated is not None and updated.get("state") == "failed" and job["kind"] != AGENT_RESEARCH_KIND:
        try:
            _persist_profile(updated)
        except Exception:
            logger.exception("persist profile failed for job %s", job["id"])
    _terminal_bookkeeping(store, job)
    return updated


def finalize_remote_job(
    store: BacktestJobStore,
    job: dict[str, Any],
    *,
    success: bool,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    data_revision: str | None = None,
) -> dict[str, Any] | None:
    """处理 worker 回传结果，完成状态、归档与业务收尾。"""
    from app.api.backtest_jobs import _extract_metrics, _json_safe, _persist_profile

    job_id = job["id"]
    kind = job["kind"]
    if not success:
        return _finish_failed(store, job, error or "worker 执行失败", data_revision)
    try:
        ctx = _verify_context(store, job)
    except Exception as exc:  # noqa: BLE001
        logger.warning("remote job %s context verification failed: %s", job_id, exc)
        return _finish_failed(store, job, str(exc), data_revision)
    result = _json_safe(result if isinstance(result, dict) else {})
    error_message = result.get("error")
    if not error_message and (ctx["locked"] is not None or ctx["assessment_sequence"] is not None):
        stats = result.get("stats", {})
        valid_full_report = isinstance(stats, dict) and (
            stats.get("mode"), stats.get("full_kind"),
        ) == ("full", "candidate_execution")
        if not valid_full_report:
            error_message = "策略初检未返回全量独立执行报告"
    guarded = (
        ctx["assessment_sequence"] if ctx["assessment_sequence"] is not None
        else (ctx["locked"]["sequence"] if ctx["formal"] else None)
    )
    if not error_message and guarded is not None:
        from app.services.performance_strategy_jobs import strategy_version_is_current

        if not strategy_version_is_current(Path(store.root.parent), int(guarded)):
            error_message = "策略在回测期间发生变化，本次初检结果已作废。"
    if error_message:
        return _finish_failed(store, job, str(error_message), data_revision)
    if kind == AGENT_RESEARCH_KIND and "result_id" not in result:
        result = {"result_id": uuid.uuid4().hex, **result}
    result_path = store.write_result(job_id, result)
    if kind in SIGNAL_JOB_KINDS:
        from app.services.performance_signals import signal_job_summary

        metrics = signal_job_summary(kind, ctx["config"], result)
    elif kind == AGENT_RESEARCH_KIND:
        metrics = {}
    else:
        metrics = _extract_metrics(
            result,
            formal=ctx["formal"],
            strategy_assessment=ctx["assessment_sequence"] is not None,
            initial_check=ctx["initial_check"],
        )
    updated = store.complete_worker_task(
        job_id, job["worker_id"], result_path=result_path, metrics=metrics,
        state="succeeded", data_revision=data_revision,
    )
    if updated is None:
        store.result_path(job_id).unlink(missing_ok=True)
        return None
    if updated.get("state") != "succeeded":
        store.result_path(job_id).unlink(missing_ok=True)
        store.signal_detail_path(job_id).unlink(missing_ok=True)
        _terminal_bookkeeping(store, job)
        return updated
    if kind != AGENT_RESEARCH_KIND:
        try:
            _persist_profile(updated)
        except Exception:
            logger.exception("persist profile failed for job %s", job_id)
    if kind == MCP_RESEARCH_KIND:
        try:
            from app.api.backtest_jobs import _record_mcp_research_baselines

            _record_mcp_research_baselines(store, updated, ctx["config"], result)
        except Exception:
            logger.exception("record mcp research baseline failed for job %s", job_id)
    if ctx["locked"] is not None and not ctx["formal"]:
        try:
            from app.services.performance_queue import PerformanceQueue

            PerformanceQueue(store).screen_batch(job_id)
        except Exception as exc:  # noqa: BLE001
            try:
                from app.services.performance_queue import PerformanceQueue

                PerformanceQueue(store).record_screening_failure(job_id, exc)
            except Exception:
                logger.exception("研究筛选失败原因写入失败: %s", job_id)
            logger.exception("研究报告已经保存，但候选筛选失败: %s", job_id)
    _terminal_bookkeeping(store, job)
    return updated
