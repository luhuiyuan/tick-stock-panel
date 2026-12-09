"""Performance catalog and confirmation of server-generated research plans."""
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.auth import COOKIE_NAME, require_management
from app.api.backtest_jobs import get_store
from app.api.strategy import _invalidate_strategy_runtime
from app.services.local_performance_baseline import (
    DEFAULT_WINDOW_DAYS,
    LOCAL_NOTICE,
    MAX_WINDOW_DAYS,
    MIN_WINDOW_DAYS,
    build_local_baseline_with_report,
)
from app.services.performance_catalog import BASELINE_GAP, PerformanceCatalog, collect_objects
from app.services.performance_queue import MAX_CONFIRM, PerformanceQueue, ResearchConflictError
from app.services.performance_signals import SignalJobs
from app.services.performance_strategy_jobs import PerformanceStrategyJobs
from app.services.workload import admit_request

router = APIRouter(prefix="/api/performance-research", tags=["performance-research"])

_WINDOW_REASONS = {
    'no_daily_data': '没有可用的日线分区',
    'insufficient_trading_days': f'区间内交易日不足 {MIN_WINDOW_DAYS} 个',
    'window_too_long': f'区间超过 {MAX_WINDOW_DAYS} 个交易日',
    'start_after_data': '起始日期晚于最新日线',
    'end_before_data': '结束日期早于最早日线',
    'invalid_start': '起始日期格式无效',
    'invalid_end': '结束日期格式无效',
    'busy': '回测任务繁忙，请稍后重试',
    'build_failed': '基准构建失败，请查看服务日志',
}


def baseline_summary(request: Request) -> dict:
    baseline = getattr(request.app.state, 'verified_signal_baseline', None)
    report = getattr(request.app.state, 'performance_baseline_report', None) or {}
    if baseline is not None:
        start, end, days = baseline.calendar[0], baseline.calendar[-1], len(baseline.calendar)
        version = baseline.snapshot()[0]
        local = bool(baseline.local)
        segments = (baseline.assessment or {}).get('validation_segments') or []
        scored = None
        if segments:
            first, last = str(segments[0][0]), str(segments[-1][1])
            scored = {'start': first, 'end': last,
                      'days': sum(1 for day in baseline.calendar if first <= day <= last)}
    else:
        start, end, days = report.get('start'), report.get('end'), report.get('days')
        version, local = None, True
        scored = ({'start': report['assess_start'], 'end': report['assess_end'],
                   'days': report['assess_days']} if report.get('assess_start') else None)
    return {
        'version': version,
        'local': local,
        'start': start,
        'end': end,
        'days': days,
        'assessed': scored,
        'coverage': report.get('coverage'),
        'reason': report.get('reason'),
        'reason_text': _WINDOW_REASONS.get(report.get('reason') or ''),
    }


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
    return {"objects": objects, "candidates": PerformanceQueue(get_store()).candidates(),
            "baseline_gap": notice, "baseline": baseline_summary(request)}


@router.get("/settings")
def get_baseline_settings(request: Request):
    """回测表现研究的时间窗口设置；保存后所有初检/扫参/策略初检都按此区间。"""
    admit_request(request, COOKIE_NAME)
    from app.services import preferences

    start, end = preferences.get_performance_baseline_range()
    return {
        "start": start, "end": end,
        "default_days": DEFAULT_WINDOW_DAYS,
        "min_days": MIN_WINDOW_DAYS, "max_days": MAX_WINDOW_DAYS,
        "baseline": baseline_summary(request),
    }


class BaselineRangeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    start: str | None = None
    end: str | None = None


@router.put("/settings", dependencies=[Depends(require_management)])
def update_baseline_settings(body: BaselineRangeIn, request: Request):
    """保存窗口并立即重建本机研究基准；正式基准优先，设置留待降级时生效。"""
    admit_request(request, COOKIE_NAME)
    from app.services import preferences

    start, end = body.start or None, body.end or None
    for value, label in ((start, "起始日期"), (end, "结束日期")):
        if value is None:
            continue
        try:
            date.fromisoformat(value)
        except ValueError:
            raise HTTPException(400, f"{label}格式应为 YYYY-MM-DD") from None
    if start and end and start > end:
        raise HTTPException(400, "起始日期不能晚于结束日期")
    current = getattr(request.app.state, "verified_signal_baseline", None)
    if current is not None and not current.local:
        preferences.set_performance_baseline_range(start, end)
        return {"start": start, "end": end, "baseline": baseline_summary(request),
                "detail": "当前使用正式历史基准；窗口设置会在降级到本机研究时生效。"}
    data_dir = request.app.state.repo.store.data_dir
    try:
        baseline, report = build_local_baseline_with_report(data_dir, start=start, end=end)
    except Exception as exc:  # noqa: BLE001 — 构建失败给出可读原因
        raise HTTPException(409, f"基准构建失败：{exc}") from exc
    if baseline is None:
        raise HTTPException(400, _WINDOW_REASONS.get(report.get('reason') or '', '基准窗口不可用'))
    preferences.set_performance_baseline_range(start, end)
    request.app.state.performance_baseline = baseline
    request.app.state.verified_signal_baseline = baseline
    request.app.state.performance_baseline_report = report
    request.app.state.performance_baseline_key = (
        start, end, str(request.app.state.repo.latest_daily_date()))
    return {"start": start, "end": end, "baseline": baseline_summary(request)}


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


class AssessBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["signal", "strategy"]
    object_id: str = Field(min_length=1, max_length=120)


class ConfirmSignalScans(BaseModel):
    model_config = ConfigDict(extra="forbid")
    versions: list[int] = Field(min_length=1, max_length=MAX_CONFIRM)


@router.post("/assess", dependencies=[Depends(require_management)])
def assess_object(body: AssessBody, request: Request):
    """列表中的单次初检: 每次点击都会新建一个任务, 已有任务运行时复用。"""
    admit_request(request, COOKIE_NAME)
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        raise HTTPException(503, "策略引擎未初始化")
    baseline = getattr(request.app.state, "verified_signal_baseline", None)
    if baseline is None:
        raise HTTPException(409, "缺少可用基准：需先发布正式历史基准，或生成可核验的本机研究基准。")
    store = get_store()
    data_dir = request.app.state.repo.store.data_dir
    objects = list(collect_objects(data_dir, engine))
    PerformanceCatalog(store).reconcile(objects, kind=body.kind)
    entry = next((item for item in objects if item[0] == body.kind and item[1] == body.object_id), None)
    if entry is None:
        raise HTTPException(404, "找不到该对象")
    try:
        if body.kind == "signal":
            return SignalJobs(store).assess(entry, baseline)
        from app.api.backtest_jobs import _daily_data_revisions

        earliest = date.fromisoformat(baseline.calendar[0])
        latest = date.fromisoformat(baseline.calendar[-1])
        return PerformanceStrategyJobs(store).assess(
            body.object_id, earliest=earliest, latest=latest, exact=True,
            data_revisions=_daily_data_revisions() if earliest and latest else None,
        )
    except ResearchConflictError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/signal-scans/confirm", dependencies=[Depends(require_management)])
def confirm_signal_scans(body: ConfirmSignalScans, request: Request):
    admit_request(request, COOKIE_NAME)
    try:
        return {"jobs": SignalJobs(get_store()).confirm(body.versions, getattr(request.app.state, "verified_signal_baseline", None))}
    except ResearchConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
