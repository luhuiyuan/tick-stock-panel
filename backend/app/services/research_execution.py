"""Evaluation admission for the single research task owner."""
import logging
from collections.abc import Callable
from time import monotonic
from typing import Any, TypeVar
from uuid import uuid4

from app.services.backtest_job_store import (
    AGENT_RESEARCH_KIND,
    BacktestJobError,
    BacktestJobStore,
    now,
)
from app.services.research_plan import (
    UNVERIFIED_INPUT_CODES,
    EvaluationBudget,
    FrozenResearchPlan,
    ResearchResolver,
    resolve_research_inputs,
)

T = TypeVar("T")
logger = logging.getLogger(__name__)


class ResearchExecution:
    """Reserve one call before invoking the evaluator; failed calls count too.

    A reservation made before cancellation may finish. Cancellation prevents
    further reservations, not interruption of an evaluator already admitted.
    """

    def __init__(
        self, store: BacktestJobStore, job_id: str, *, deadline: float,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.store = store
        self.job_id = job_id
        self.deadline = deadline
        self.clock = clock

    def _check(self, job) -> None:
        if not job or job["kind"] != AGENT_RESEARCH_KIND:
            raise BacktestJobError("BAD_KIND", "任务不是 Agent 研究")
        if job["state"] in {"cancelling", "cancelled"}:
            raise BacktestJobError("RESEARCH_CANCELLED", "研究已取消")
        if job["state"] != "running":
            raise BacktestJobError("RESEARCH_NOT_RUNNING", "研究任务未运行")
        if self.clock() >= self.deadline:
            raise BacktestJobError("RESEARCH_DEADLINE", "研究已达到执行期限")

    def checkpoint(self) -> None:
        """Check stop intent before candidate generation without charging an evaluation."""
        self._check(self.store.get(self.job_id))

    def note_diagnostics(self, stress: list[dict]) -> None:
        """Persist only stage completion metadata, never a partial result archive."""
        with self.store.transaction(self.job_id) as job:
            metrics = dict(job["metrics"] or {})
            metrics["stress_coverage"] = [{key: stage[key] for key in ("multiplier", "status", "reason")}
                                          for stage in stress]
            job["metrics"] = metrics

    def evaluate(self, evaluate: Callable[[], T]) -> T:
        with self.store.transaction(self.job_id) as job:
            self._check(job)
            budget = EvaluationBudget(**job["config"]["request"]["budget"])
            metrics = dict(job["metrics"] or {})
            used = metrics.get("evaluation_calls", 0)
            if used >= budget.total_calls:
                raise BacktestJobError("RESEARCH_BUDGET", "研究已用完评价预算")
            metrics["evaluation_calls"] = used + 1
            job["metrics"] = metrics
        return evaluate()


def evaluate_claimed_research(
    store: BacktestJobStore,
    job_id: str,
    *,
    deadline: float,
    resolve: ResearchResolver,
    run: Callable[[FrozenResearchPlan, ResearchExecution], list[Any]],
    clock: Callable[[], float] = monotonic,
) -> list[Any]:
    """Run a claimed job once. The caller owns the shared worker slot.

    The domain adapter must use the exact versioned inputs in the plan and
    route every evaluation through the guard. This function does not claim jobs.
    """
    job = store.get(job_id)
    if not job or job["kind"] != AGENT_RESEARCH_KIND or job["state"] not in {"running", "cancelling"}:
        raise BacktestJobError("RESEARCH_NOT_RUNNING", "研究任务未领取")
    guard = ResearchExecution(store, job_id, deadline=deadline, clock=clock)
    if job["state"] == "cancelling":
        raise BacktestJobError("RESEARCH_CANCELLED", "研究已取消")
    if clock() >= deadline:
        raise BacktestJobError("RESEARCH_DEADLINE", "研究已达到执行期限")
    snapshot = job["config"]["request"]
    plan = FrozenResearchPlan.restore(snapshot)
    try:
        plan.verify_resolution(resolve_research_inputs(resolve, plan.request()))
        if plan.fingerprint != job["config"]["plan_fingerprint"]:
            raise ValueError("Research plan has changed")
    except (ValueError, BacktestJobError) as exc:
        if isinstance(exc, BacktestJobError) and exc.code not in UNVERIFIED_INPUT_CODES:
            raise
        raise BacktestJobError("PLAN_INPUT_DRIFT", "无法验证已冻结的研究输入或预算") from exc
    items = run(plan, guard)
    if not isinstance(items, list):
        raise ValueError("Research result items must be a list")
    return items


class _DetachedResearchExecution:
    """无任务库版执行守卫（远程 worker 使用）：预算与取消仅在本地内存校验。"""

    def __init__(self, config: dict[str, Any], *, deadline: float,
                 cancel_check: Callable[[], bool] = lambda: False,
                 clock: Callable[[], float] = monotonic) -> None:
        self.config = config
        self.deadline = deadline
        self.cancel_check = cancel_check
        self.clock = clock
        self.used = 0

    def _check(self) -> None:
        if self.cancel_check():
            raise BacktestJobError("RESEARCH_CANCELLED", "研究已取消")
        if self.clock() >= self.deadline:
            raise BacktestJobError("RESEARCH_DEADLINE", "研究已达到执行期限")

    def checkpoint(self) -> None:
        self._check()

    def note_diagnostics(self, stress: list[dict]) -> None:
        return None

    def evaluate(self, evaluate: Callable[[], T]) -> T:
        self._check()
        budget = EvaluationBudget(**self.config["request"]["budget"])
        if self.used >= budget.total_calls:
            raise BacktestJobError("RESEARCH_BUDGET", "研究已用完评价预算")
        self.used += 1
        return evaluate()


def evaluate_detached_research(
    config: dict[str, Any], *, deadline: float,
    resolve: ResearchResolver,
    run: Callable[[FrozenResearchPlan, Any], list[Any]],
    cancel_check: Callable[[], bool] = lambda: False,
    clock: Callable[[], float] = monotonic,
) -> list[Any]:
    """远程 worker 上执行 agent_research：不依赖云端任务库，输入由 claim 任务包下发。"""
    snapshot = config["request"]
    plan = FrozenResearchPlan.restore(snapshot)
    try:
        plan.verify_resolution(resolve_research_inputs(resolve, plan.request()))
        if plan.fingerprint != config.get("plan_fingerprint"):
            raise ValueError("Research plan has changed")
    except (ValueError, BacktestJobError) as exc:
        if isinstance(exc, BacktestJobError) and exc.code not in UNVERIFIED_INPUT_CODES:
            raise
        raise BacktestJobError("PLAN_INPUT_DRIFT", "无法验证已冻结的研究输入或预算") from exc
    guard = _DetachedResearchExecution(config, deadline=deadline, cancel_check=cancel_check, clock=clock)
    items = run(plan, guard)
    if not isinstance(items, list):
        raise ValueError("Research result items must be a list")
    return items


def execute_claimed_research(store, job_id, *, deadline, resolve, run, clock=monotonic):
    """In-process harness for controlled adapter tests."""
    _finish(store, job_id, deadline, lambda: evaluate_claimed_research(
        store, job_id, deadline=deadline, resolve=resolve, run=run, clock=clock), clock=clock)


def _finish(store, job_id, deadline, evaluate, *, clock=monotonic):
    deadline_at = deadline if callable(deadline) else lambda: deadline
    result_path = None
    error = None
    try:
        items = evaluate()
        if clock() >= deadline_at():
            raise BacktestJobError('RESEARCH_DEADLINE', '研究已达到执行期限')
        if store.get(job_id)['state'] == 'running':
            result_path = store.write_result(job_id, {"result_id": uuid4().hex, "items": items})
    except BacktestJobError as exc:
        error = exc.code
    except Exception:  # noqa: BLE001 - keep worker details internal
        logger.error("Research job %s failed", job_id)
        error = "RESEARCH_EXECUTION_FAILED"

    published = False
    try:
        with store.transaction(job_id) as row:
            if row["state"] == "cancelling":
                row.update(state="cancelled", error="RESEARCH_CANCELLED", finished_at=now())
            elif row["state"] == "running":
                if not error and clock() >= deadline_at():
                    error = "RESEARCH_DEADLINE"
                if error:
                    row.update(state="failed", error=error, finished_at=now())
                else:
                    row.update(state="succeeded", result_path=result_path, finished_at=now())
            publish = row["state"] == "succeeded" and row["result_path"] == result_path
        published = publish
    finally:
        if result_path and not published:
            store.result_path(job_id).unlink(missing_ok=True)


def make_isolated_research_runner(evidence_pins, *, timeout_seconds: int = 600, slot_wait_seconds: int = 120):
    from app.backtest.worker import BacktestWorkerError, _effective_rss_limit_bytes, run_worker_task
    from app.services.heavy_job_limiter import shared_heavy_job_limiter
    from app.services.shared_work import WorkBusyError

    if type(timeout_seconds) is not int or not 0 < timeout_seconds <= 1800:
        raise ValueError('Invalid research deadline')
    if type(slot_wait_seconds) is not int or not 0 < slot_wait_seconds <= 1800:
        raise ValueError('Invalid research slot wait')

    def run(job, store):
        job_id = job['id']

        class CancelIntent:
            def is_set(self):
                return store.get(job_id)['state'] != 'running'

        intent = CancelIntent()
        deadline = float('inf')

        def evaluate():
            nonlocal deadline
            try:
                acquired = shared_heavy_job_limiter.acquire('normal', timeout=slot_wait_seconds, cancel_event=intent)
            except WorkBusyError:
                acquired = False
            if not acquired:
                raise BacktestJobError('RESEARCH_SLOT_TIMEOUT', '未取得研究执行资源')
            try:
                deadline = monotonic() + timeout_seconds
                if intent.is_set():
                    raise BacktestJobError('RESEARCH_CANCELLED', '研究已取消')
                # Whole-universe research materializes ~5.6M bars; 1 GiB cut it off
                # mid-flight, so the research cap is 3 GiB (still below the UX default).
                cap = 3 * 1024**3
                rss_limit = min(_effective_rss_limit_bytes() or cap, cap)
                task = {'kind': 'agent_research', 'data_dir': str(store.root.parent), 'job_id': job_id,
                        'deadline': deadline, 'evidence_pins': evidence_pins}
                try:
                    return run_worker_task(task, cancel_event=intent, rss_limit_bytes=rss_limit,
                                           timeout_seconds=timeout_seconds)['items']
                except BacktestWorkerError as exc:
                    raise BacktestJobError(exc.code, '研究子进程未完成') from exc
            finally:
                shared_heavy_job_limiter.release('normal')

        _finish(store, job_id, lambda: deadline, evaluate)

    return run
