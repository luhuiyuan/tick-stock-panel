"""Performance catalog and confirmation of server-generated research plans."""
import logging
from datetime import date, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from app.api.auth import COOKIE_NAME, require_management
from app.api.backtest_jobs import get_store
from app.services.backtest_job_store import BacktestJobError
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
from app.services.performance_strategy_jobs import (
    PerformanceStrategyJobs,
    strategy_assessment_unavailable_reason,
)
from app.services.signal_definition import describe_signal
from app.services.workload import admit_request

router = APIRouter(prefix="/api/performance-research", tags=["performance-research"])
logger = logging.getLogger(__name__)
# 批量初检一次最多接收的对象数; 当前目录里信号约 800+、策略约 200, 留出余量。
MAX_BATCH_ASSESS = 1000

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
    baseline = getattr(request.app.state, "verified_signal_baseline", None)
    if baseline is not None:
        from app.services.performance_baseline_state import sync_signal_baseline_preference

        sync_signal_baseline_preference(baseline)
    catalog = PerformanceCatalog(get_store())
    catalog.reconcile(collect_objects(request.app.state.repo.store.data_dir, engine))
    objects = catalog.list_current()
    active = baseline.snapshot()[0] if baseline is not None else None
    states = get_store().strategy_research_summaries(
        [str(row["id"]) for row in objects if row.get("kind") == "strategy"])
    for row in objects:
        # A completed assessment pins its own baseline and fact-file hash. If no
        # baseline is currently available, that immutable evidence can still
        # support a user-confirmed scan; a known newer baseline still invalidates it.
        row["can_scan"] = row["can_scan"] and (active is None or row["baseline_version"] == active)
        if row.get("kind") == "strategy":
            row["research_state"] = states.get(str(row["id"]), {"state": "idle", "locked": False})
    notice = LOCAL_NOTICE if active and baseline.local else ("标准信号基准已发布。" if active else BASELINE_GAP)
    if getattr(request.app.state, "formal_baseline_rejected", False):
        notice = "正式历史基准校验失败；未运行标准初检。" + (f"{notice}" if active else "")
    return {"objects": objects, "candidates": PerformanceQueue(get_store()).candidates(),
            "baseline_gap": notice, "baseline": baseline_summary(request)}


@router.get("/storage")
def assessment_storage():
    """初检结果存储占用统计：信号统计/明细分开，策略为结果文件。"""
    from app.services.assessment_storage import assessment_storage_stats

    return assessment_storage_stats(get_store())


class StrategyLockIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=1, max_length=500)


@router.get("/strategies/{strategy_id}/research-state")
def strategy_research_state(strategy_id: str, request: Request):
    """策略研究锁、租约持有人与当前/最近任务状态。"""
    admit_request(request, COOKIE_NAME)
    return get_store().strategy_research_state(strategy_id)


@router.get("/strategies/{strategy_id}/research-history")
def strategy_research_history(
    strategy_id: str, request: Request,
    offset: int = Query(0, ge=0), limit: int = Query(20, ge=1, le=200),
    status: str | None = None, source: str | None = None, only_better: bool = False,
):
    """按策略列出页面回测与 MCP 研究的每条记录（参数、区间、指标、相对同区间基线差值）。"""
    admit_request(request, COOKIE_NAME)
    items, total, next_offset = get_store().list_strategy_backtests(
        strategy_id, status=status or None, source=source or None,
        only_better=only_better, offset=offset, limit=limit,
    )
    return {"items": items, "total": total, "next_offset": next_offset}


@router.post("/strategies/{strategy_id}/lock", dependencies=[Depends(require_management)])
def lock_strategy_endpoint(strategy_id: str, body: StrategyLockIn, request: Request):
    """人工锁定策略：禁止新的 MCP 研究提交，并使当前研究租约立即失效。"""
    admit_request(request, COOKIE_NAME)
    try:
        lock = get_store().lock_strategy(strategy_id, reason=body.reason.strip(), locked_by="面板")
    except BacktestJobError as exc:
        if exc.code == "ALREADY_LOCKED":
            raise HTTPException(409, str(exc)) from exc
        raise
    return {"lock": lock, "state": get_store().strategy_research_state(strategy_id)}


@router.delete("/strategies/{strategy_id}/lock", dependencies=[Depends(require_management)])
def unlock_strategy_endpoint(strategy_id: str, request: Request):
    admit_request(request, COOKIE_NAME)
    removed = get_store().unlock_strategy(strategy_id)
    return {"unlocked": removed, "state": get_store().strategy_research_state(strategy_id)}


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
    saved_start, saved_end = preferences.get_performance_baseline_range()
    latest = request.app.state.repo.latest_daily_date()
    request.app.state.performance_baseline = baseline
    request.app.state.verified_signal_baseline = baseline
    request.app.state.performance_baseline_report = report
    request.app.state.performance_baseline_key = (
        saved_start, saved_end, str(latest))
    from app.services.performance_baseline_state import save_local_baseline_index

    save_local_baseline_index(
        data_dir, baseline, report, start=saved_start, end=saved_end,
        latest_daily_date=latest)
    return {"start": start, "end": end, "baseline": baseline_summary(request)}


@router.get("/versions/{kind}/{object_id}")
def list_versions(kind: str, object_id: str, request: Request):
    versions = PerformanceCatalog(get_store()).versions(kind, object_id)
    if not versions:
        raise HTTPException(404, "找不到该对象的计算版本")
    if kind == "signal":
        # 详情页要在名称旁显示"这个信号在判什么"，定义随版本一起返回，避免前端再拉全量信号库。
        repo = getattr(request.app.state, "repo", None)
        data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
        if data_dir is not None:
            definition = describe_signal(data_dir, object_id)
            for row in versions:
                row["definition"] = definition
    return {"versions": versions}


# 缩略 K 线窗口：触发日前 15 根、后 12 根，足够看清形态与持有期。
KLINE_BARS_BEFORE = 15
KLINE_BARS_AFTER = 12
# 交易日转自然日的余量，覆盖周末与长假。
KLINE_PAD_DAYS = 45


def _iso(day) -> str:
    return day.isoformat() if isinstance(day, date) else str(day)[:10]


def _attach_bars(repo, events: list[dict]) -> None:
    """给本页事件补缩略 K 线：只读这一页涉及的股票与日期，失败就不画。"""
    if repo is None or not events:
        return
    try:
        days = [date.fromisoformat(_iso(event["date"])) for event in events]
        symbols = sorted({str(event["symbol"]) for event in events})
        frame = repo.load_enriched_ohlcv(symbols, min(days) - timedelta(days=KLINE_PAD_DAYS),
                                         max(days) + timedelta(days=KLINE_PAD_DAYS))
    except Exception:  # noqa: BLE001 - 画不出 K 线不该让明细整页打不开
        return
    if frame is None or frame.is_empty():
        return
    by_symbol: dict[str, list[dict]] = {}
    for row in frame.iter_rows(named=True):
        prices = [row.get(key) for key in ("open", "high", "low", "close")]
        if any(value is None or float(value) <= 0 for value in prices):
            continue
        by_symbol.setdefault(str(row["symbol"]), []).append({
            "date": _iso(row["date"]),
            **{key: round(float(row[key]), 3) for key in ("open", "high", "low", "close")},
        })
    for bars in by_symbol.values():
        bars.sort(key=lambda bar: bar["date"])
    for event in events:
        bars = by_symbol.get(str(event["symbol"]), [])
        center = _iso(event["date"])
        index = next((i for i, bar in enumerate(bars) if bar["date"] >= center), None)
        event["bars"] = [] if index is None else bars[
            max(0, index - KLINE_BARS_BEFORE):index + KLINE_BARS_AFTER + 1
        ]


# 放大图窗口：触发前 90 根、后 60 根，密度接近常规 K 线图。
KLINE_ZOOM_BEFORE = 90
KLINE_ZOOM_AFTER = 60
# 额外前置根数：技术指标（MA60）要用窗口外的数据预热，才算得出窗口首日的值。
KLINE_ZOOM_LEAD = 60
# 交易日转自然日的余量：90 + 60 + 60 根 ≈ 210 个交易日。
KLINE_ZOOM_PAD_DAYS = 330


@router.get("/signal-events/{job_id}/zoom")
def signal_event_zoom(
    request: Request, job_id: str,
    symbol: str = Query(..., min_length=1, max_length=16),
    day: date = Query(..., description="触发日 YYYY-MM-DD"),
):
    """单条触发的放大 K 线：只读该股前后的日线，不碰初检结果。"""
    store = get_store()
    job = store.get(job_id)
    if job is None or job["kind"] != "signal_assessment":
        raise HTTPException(404, "找不到信号初检任务")
    repo = getattr(request.app.state, "repo", None)
    empty = {"symbol": symbol, "day": day.isoformat(), "lead": 0, "bars": []}
    if repo is None:
        return empty
    try:
        frame = repo.load_enriched_ohlcv([symbol], day - timedelta(days=KLINE_ZOOM_PAD_DAYS),
                                         day + timedelta(days=KLINE_ZOOM_PAD_DAYS))
    except Exception:  # noqa: BLE001
        return empty
    if frame is None or frame.is_empty():
        return empty
    bars = []
    for row in frame.sort("date").iter_rows(named=True):
        prices = [row.get(key) for key in ("open", "high", "low", "close")]
        if any(value is None or float(value) <= 0 for value in prices):
            continue
        volume = row.get("volume")
        bars.append({"date": _iso(row["date"]),
                     **{key: round(float(row[key]), 3) for key in ("open", "high", "low", "close")},
                     "volume": None if volume is None else round(float(volume), 2)})
    index = next((i for i, bar in enumerate(bars) if bar["date"] >= day.isoformat()), None)
    if index is None:
        return empty
    first = max(0, index - KLINE_ZOOM_BEFORE)
    start = max(0, first - KLINE_ZOOM_LEAD)
    return {"symbol": symbol, "day": day.isoformat(), "lead": first - start, "bars": bars[
        start:index + KLINE_ZOOM_AFTER + 1
    ]}


@router.get("/signal-events/{job_id}")
def list_signal_events(
    request: Request, job_id: str,
    offset: int = Query(0, ge=0), limit: int = Query(30, ge=1, le=48),
):
    import polars as pl

    store = get_store()
    job = store.get(job_id)
    if job is None or job["kind"] != "signal_assessment":
        raise HTTPException(404, "找不到信号初检任务")
    if job["state"] != "succeeded":
        raise HTTPException(409, "初检尚未完成")
    metrics = job.get("metrics") or {}
    total = metrics.get("trigger_detail_rows")
    if total is None:
        return {"available": False, "total": 0, "events": []}
    detail_path = store.signal_detail_path(job_id)
    if metrics.get("detail_pruned"):
        return {"available": False, "total": total, "events": [], "pruned": True}
    if not detail_path.exists():
        return {"available": False, "total": total, "events": [], "pruned": False}
    try:
        events = pl.scan_parquet(detail_path, glob=False, parallel="none").slice(
            offset, limit,
        ).collect(engine="streaming").to_dicts()
    except (OSError, pl.exceptions.PolarsError) as exc:
        raise HTTPException(404, "触发明细存档不可读取") from exc
    for event in events:
        for key in ("date", "entry_day", "end_day"):
            if event.get(key) is not None:
                event[key] = _iso(event[key])
    _attach_bars(getattr(request.app.state, "repo", None), events)
    return {"available": True, "total": total, "events": events,
            "bars_window": {"before": KLINE_BARS_BEFORE, "after": KLINE_BARS_AFTER}}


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


class AssessBatchBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["signal", "strategy"]
    object_ids: list[str] = Field(min_length=1, max_length=MAX_BATCH_ASSESS)


class ConfirmSignalScans(BaseModel):
    model_config = ConfigDict(extra="forbid")
    versions: list[int] = Field(min_length=1, max_length=MAX_CONFIRM)


def _require_assessment_context(request: Request):
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        raise HTTPException(503, "策略引擎未初始化")
    baseline = getattr(request.app.state, "verified_signal_baseline", None)
    if baseline is not None:
        from app.services.performance_baseline_state import sync_signal_baseline_preference

        sync_signal_baseline_preference(baseline)
    if baseline is None:
        # 启动预热未赶上或 owner 线程被锁/长任务占用时，按需补建一次并缓存；
        # 仍失败才返回 409，同时带上可展示的原因。
        try:
            from app.services.performance_baseline_state import ensure_performance_baseline

            baseline = ensure_performance_baseline(request.app, build_timeout=3.0)
        except Exception:  # noqa: BLE001 — 补建异常不掩盖原始 409 语义
            logger.exception("按需构建本机研究基准失败")
            baseline = None
    if baseline is None:
        report = getattr(request.app.state, "performance_baseline_report", None) or {}
        reason = _WINDOW_REASONS.get(report.get("reason") or "")
        detail = "缺少可用基准：需先发布正式历史基准，或生成可核验的本机研究基准。"
        if reason:
            detail = f"{detail}（{reason}）"
        raise HTTPException(409, detail)
    return engine, baseline


def _assess_entry(kind: str, object_id: str, entry, store, baseline) -> dict:
    if kind == "signal":
        return SignalJobs(store).assess(entry, baseline)
    from app.api.backtest_jobs import _daily_data_revisions

    payload = entry[4] if len(entry) > 4 and isinstance(entry[4], dict) else {}
    if reason := strategy_assessment_unavailable_reason(payload.get("meta")):
        raise ResearchConflictError(reason)
    from app.services.performance_strategy_jobs import strategy_assessment_asset_type

    earliest = date.fromisoformat(baseline.calendar[0])
    latest = date.fromisoformat(baseline.calendar[-1])
    return PerformanceStrategyJobs(store).assess(
        object_id, earliest=earliest, latest=latest, exact=True,
        data_revisions=_daily_data_revisions() if earliest and latest else None,
        asset_type=strategy_assessment_asset_type(payload.get("meta")),
    )


@router.post("/assess", dependencies=[Depends(require_management)])
def assess_object(body: AssessBody, request: Request):
    """列表中的单次初检: 每次点击都会新建一个任务, 已有任务运行时复用。"""
    admit_request(request, COOKIE_NAME)
    engine, baseline = _require_assessment_context(request)
    store = get_store()
    data_dir = request.app.state.repo.store.data_dir
    objects = list(collect_objects(data_dir, engine))
    PerformanceCatalog(store).reconcile(objects, kind=body.kind)
    entry = next((item for item in objects if item[0] == body.kind and item[1] == body.object_id), None)
    if entry is None:
        raise HTTPException(404, "找不到该对象")
    try:
        return _assess_entry(body.kind, body.object_id, entry, store, baseline)
    except ResearchConflictError as exc:
        raise HTTPException(409, str(exc)) from exc


@router.post("/assess-batch", dependencies=[Depends(require_management)])
def assess_objects_batch(body: AssessBatchBody, request: Request):
    """列表批量初检: 对给定对象逐个提交初检任务。

    单个对象失败(分钟信号、已停用、找不到等)不影响其余对象, 逐条返回结果。
    策略初检为全市场回测, 任务在队列中串行执行, 提交数量较多时需要较长时间。
    """
    admit_request(request, COOKIE_NAME)
    engine, baseline = _require_assessment_context(request)
    store = get_store()
    data_dir = request.app.state.repo.store.data_dir
    objects = list(collect_objects(data_dir, engine))
    PerformanceCatalog(store).reconcile(objects, kind=body.kind)
    entries = {(item[0], item[1]): item for item in objects}
    results: list[dict] = []
    submitted = reused = failed = 0
    for object_id in dict.fromkeys(body.object_ids):
        entry = entries.get((body.kind, object_id))
        if entry is None:
            results.append({"object_id": object_id, "error": "找不到该对象"})
            failed += 1
            continue
        try:
            outcome = _assess_entry(body.kind, object_id, entry, store, baseline)
        except ResearchConflictError as exc:
            results.append({"object_id": object_id, "error": str(exc)})
            failed += 1
        except Exception as exc:  # noqa: BLE001 — 单个对象异常不拖垮整批
            logger.exception("批量初检提交失败: %s %s", body.kind, object_id)
            results.append({"object_id": object_id, "error": f"提交失败: {exc}"})
            failed += 1
        else:
            if outcome.get("reused"):
                reused += 1
            else:
                submitted += 1
            results.append({"object_id": object_id, **outcome})
    return {"kind": body.kind, "submitted": submitted, "reused": reused, "failed": failed, "results": results}


@router.post("/signal-scans/confirm", dependencies=[Depends(require_management)])
def confirm_signal_scans(body: ConfirmSignalScans, request: Request):
    admit_request(request, COOKIE_NAME)
    try:
        return {"jobs": SignalJobs(get_store()).confirm(body.versions, getattr(request.app.state, "verified_signal_baseline", None))}
    except ResearchConflictError as exc:
        raise HTTPException(409, str(exc)) from exc
