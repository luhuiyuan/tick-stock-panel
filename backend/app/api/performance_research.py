"""Performance catalog and confirmation of server-generated research plans."""
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.auth import COOKIE_NAME, require_management
from app.api.backtest_jobs import get_store
from app.api.strategy import _invalidate_strategy_runtime
from app.services.local_performance_baseline import LOCAL_NOTICE
from app.services.performance_catalog import BASELINE_GAP, PerformanceCatalog, collect_objects
from app.services.performance_queue import MAX_CONFIRM, PerformanceQueue, ResearchConflictError
from app.services.performance_signals import SignalJobs
from app.services.workload import admit_request

router = APIRouter(prefix="/api/performance-research", tags=["performance-research"])


@router.get("")
def list_objects(request: Request):
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        raise HTTPException(503, "策略引擎未初始化")
    catalog = PerformanceCatalog(get_store())
    catalog.reconcile(collect_objects(request.app.state.repo.store.data_dir, engine))
    objects = catalog.list_current()
    baseline = getattr(request.app.state, "verified_signal_baseline", None)
    active = baseline.snapshot()[0] if baseline is not None else None
    for row in objects:
        # A completed assessment pins its own baseline and fact-file hash. If no
        # baseline is currently available, that immutable evidence can still
        # support a user-confirmed scan; a known newer baseline still invalidates it.
        row["can_scan"] = row["can_scan"] and (active is None or row["baseline_version"] == active)
    notice = LOCAL_NOTICE if active and baseline.local else ("标准信号基准已发布。" if active else BASELINE_GAP)
    if getattr(request.app.state, "formal_baseline_rejected", False):
        notice = "正式历史基准校验失败；未运行标准初检。" + (f"{notice}" if active else "")
    return {"objects": objects, "candidates": PerformanceQueue(get_store()).candidates(), "baseline_gap": notice}


@router.get("/versions/{kind}/{object_id}")
def list_versions(kind: str, object_id: str):
    versions = PerformanceCatalog(get_store()).versions(kind, object_id)
    if not versions:
        raise HTTPException(404, "找不到该对象的计算版本")
    return {"versions": versions}


@router.get("/signal-events/{job_id}")
def list_signal_events(job_id: str, offset: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=100)):
    import polars as pl

    store = get_store()
    job = store.get(job_id)
    if job is None or job["kind"] != "signal_assessment":
        raise HTTPException(404, "找不到信号初检任务")
    if job["state"] != "succeeded":
        raise HTTPException(409, "初检尚未完成")
    total = (job.get("metrics") or {}).get("trigger_detail_rows")
    if total is None:
        return {"available": False, "total": 0, "events": []}
    try:
        events = pl.scan_parquet(store.signal_detail_path(job_id), glob=False, parallel="none").slice(
            offset, limit,
        ).collect(engine="streaming").to_dicts()
    except (OSError, pl.exceptions.PolarsError) as exc:
        raise HTTPException(404, "触发明细存档不可读取") from exc
    return {"available": True, "total": total, "events": events}


class ConfirmPlans(BaseModel):
    model_config = ConfigDict(extra="forbid")
    plan_ids: list[str] = Field(min_length=1, max_length=MAX_CONFIRM)


@router.get("/plans")
def list_plans(request: Request):
    baseline = getattr(request.app.state, "verified_signal_baseline", None)
    plans = PerformanceQueue(get_store()).list()
    if baseline is None:
        generation = {"status": "data_insufficient", "reason": BASELINE_GAP}
    elif baseline.local:
        generation = {"status": "research_only", "reason": LOCAL_NOTICE}
    else:
        generation = {
            "status": "waiting_for_reconciliation",
            "reason": "正式信号历史基准已加载，正在等待后台核查策略研究输入。",
        }
    strategy_generation = getattr(request.app.state, "strategy_plan_generation", None)
    if strategy_generation is not None:
        generation = strategy_generation
    return {"plans": plans, "generation": generation}


@router.get("/batches")
def list_batches(limit: int = 100):
    if not 1 <= limit <= 500:
        raise HTTPException(422, "limit 必须在 1 至 500 之间")
    return {"batches": PerformanceQueue(get_store()).batches(limit=limit)}


@router.post("/plans/confirm", dependencies=[Depends(require_management)])
def confirm_plans(body: ConfirmPlans, request: Request):
    admit_request(request, COOKIE_NAME)
    try:
        return {"jobs": PerformanceQueue(get_store()).confirm(body.plan_ids)}
    except ResearchConflictError as exc:
        raise HTTPException(409, str(exc)) from exc


class ReviewCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["reject", "archive", "restore"]


@router.post("/candidates/{plan_id}", dependencies=[Depends(require_management)])
def review_candidate(plan_id: str, body: ReviewCandidate):
    try:
        PerformanceQueue(get_store()).review(plan_id, body.action)
        return {"ok": True}
    except ResearchConflictError as exc:
        raise HTTPException(409, str(exc)) from exc


class ApproveCandidate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(default="", max_length=120)


@router.post("/candidates/{plan_id}/approve", dependencies=[Depends(require_management)])
def approve_candidate(plan_id: str, body: ApproveCandidate, request: Request):
    admit_request(request, COOKIE_NAME)
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        raise HTTPException(503, "策略引擎未初始化")
    data_dir = request.app.state.repo.store.data_dir
    store = get_store()
    try:
        result = PerformanceQueue(store).approve(plan_id, body.name, data_dir=data_dir, engine=engine)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    if not result["reused"]:
        _invalidate_strategy_runtime(request)
    return result


class ConfirmSignalScans(BaseModel):
    model_config = ConfigDict(extra="forbid")
    versions: list[int] = Field(min_length=1, max_length=MAX_CONFIRM)


@router.post("/signal-scans/confirm", dependencies=[Depends(require_management)])
def confirm_signal_scans(body: ConfirmSignalScans, request: Request):
    admit_request(request, COOKIE_NAME)
    try:
        return {"jobs": SignalJobs(get_store()).confirm(body.versions, getattr(request.app.state, "verified_signal_baseline", None))}
    except ResearchConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
