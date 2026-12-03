"""Unified async backtest job queue (strategy / robust_optimize / walkforward).

Replaces the old SSE-bound in-memory jobs with a persistent, pollable queue:
submit returns immediately with a job_id, a single owner thread drains queued
jobs through the existing spawn-isolated worker + heavy-job limiter, and full
results are archived as gzip for later replay/inspection.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import os
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from app.api.auth import COOKIE_NAME
from app.backtest.price_basis import BacktestPriceBasis
from app.config import settings
from app.market_time import cn_today
from app.services.backtest_job_store import (
    ACTIVE,
    KINDS,
    TERMINAL,
    BacktestJobStore,
)
from app.services.engine_jobs.daily_snapshot import DailySnapshotRef
from app.services import strategy_profile
from app.services.workload import admit_request, workload

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/backtest-jobs", tags=["backtest-jobs"])

FACTOR_DEFAULT_DAYS = 180
STRATEGY_DEFAULT_DAYS = 365 * 3
BACKTEST_MAX_SERVER_DAYS = 186

# ── shared singleton state (module level) ──────────────────────────────
_store: BacktestJobStore | None = None
_owner_lock_stream = None
_owner_thread: threading.Thread | None = None
_stop_event = threading.Event()
_cancel_events: dict[str, threading.Event] = {}
_cancel_lock = threading.Lock()
_init_lock = threading.Lock()


def _json_safe(obj: Any) -> Any:
    import math
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _json_safe(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_json_safe(v) for v in obj]
    return obj


def _daily_data_revisions() -> dict[str, str]:
    from app.api.backtest import _daily_data_revisions as impl
    return impl()


def get_store() -> BacktestJobStore:
    global _store
    if _store is None:
        with _init_lock:
            if _store is None:
                _store = BacktestJobStore(settings.data_dir)
    return _store


def _cancel_event_for(job_id: str) -> threading.Event:
    with _cancel_lock:
        ev = _cancel_events.get(job_id)
        if ev is None:
            ev = threading.Event()
            _cancel_events[job_id] = ev
        return ev


# ── config builders (mirror backtest.py stream endpoints exactly) ──────

def _parse_json(raw: Any, *, default: Any = None, label: str = "参数") -> Any:
    if raw is None or raw == "":
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError) as exc:
        raise HTTPException(400, f"{label}必须是有效 JSON") from exc


def _symbol_list(symbols: str | None) -> list[str] | None:
    return [s.strip() for s in symbols.split(",") if s.strip()] if symbols else None


def _resolve_dates(start: Any, end: Any, default_days: int) -> tuple[date, date]:
    try:
        end_date = date.fromisoformat(end) if end else cn_today()
        start_date = date.fromisoformat(start) if start else None
    except (ValueError, TypeError) as e:
        raise HTTPException(400, f"日期格式错误: {e}") from e
    if start_date is None:
        start_date = end_date - timedelta(days=default_days)
    return start_date, end_date


def _opt_backtest_kwargs(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "matching": cfg.get("matching", "open_t+1"),
        "fees_pct": float(cfg.get("fees_pct", 0.0002)),
        "commission_pct": cfg.get("commission_pct"),
        "stamp_tax_pct": cfg.get("stamp_tax_pct"),
        "slippage_bps": float(cfg.get("slippage_bps", 5.0)),
        "max_positions": int(cfg.get("max_positions", 10)),
        "max_exposure_pct": float(cfg.get("max_exposure_pct", 1.0)),
        "initial_capital": float(cfg.get("initial_capital", 1_000_000.0)),
        "position_sizing": cfg.get("position_sizing", "equal"),
        "mode": cfg.get("mode", "position"),
        "holding_days": int(cfg.get("holding_days", 5)),
    }


def _build_strategy_config(payload: dict[str, Any]) -> tuple[Any, bool]:
    """Returns (StrategyBacktestConfig, pinned_daily)."""
    from app.backtest.strategy import StrategyBacktestConfig

    snapshot_raw = payload.get("snapshot")
    snapshot_ref = None
    if snapshot_raw:
        try:
            if isinstance(snapshot_raw, str):
                snapshot_ref = DailySnapshotRef.model_validate_json(snapshot_raw)
            else:
                snapshot_ref = DailySnapshotRef.model_validate(snapshot_raw)
        except Exception as exc:
            raise HTTPException(400, "回测快照标识无效") from exc
    start_date, end_date = _resolve_dates(
        payload.get("start"), payload.get("end"), FACTOR_DEFAULT_DAYS
    )
    if not snapshot_ref and not payload.get("start"):
        # full-history default when start empty: use earliest local daily date
        try:
            from app.tickflow.repository import KlineRepository, DataStore
            repo = KlineRepository(DataStore(settings.data_dir, defer_database=True))
            earliest = repo.earliest_daily_date()
        except Exception:
            earliest = None
        start_date = earliest or (end_date - timedelta(days=FACTOR_DEFAULT_DAYS))
    params = _parse_json(payload.get("params"), label="params")
    overrides = _parse_json(payload.get("overrides"), label="overrides")
    regime_filter = _parse_json(payload.get("regime_filter"), label="regime_filter")
    position_policy_params = _parse_json(payload.get("position_policy_params"), label="position_policy_params")
    entry_filters = _parse_json(payload.get("entry_filters"), label="entry_filters")

    cfg = StrategyBacktestConfig(
        strategy_id=payload["strategy_id"],
        symbols=_symbol_list(payload.get("symbols")),
        start=start_date,
        end=end_date,
        params=params,
        overrides=overrides,
        matching=payload.get("matching", "open_t+1"),
        entry_fill=payload.get("entry_fill"),
        exit_fill=payload.get("exit_fill"),
        fees_pct=float(payload.get("fees_pct", 0.0002)),
        commission_pct=payload.get("commission_pct"),
        stamp_tax_pct=payload.get("stamp_tax_pct"),
        slippage_bps=float(payload.get("slippage_bps", 5.0)),
        max_positions=int(payload.get("max_positions", 10)),
        max_exposure_pct=float(payload.get("max_exposure_pct", 1.0)),
        initial_capital=float(payload.get("initial_capital", 1_000_000.0)),
        position_sizing=payload.get("position_sizing", "equal"),
        position_policy=payload.get("position_policy"),
        position_policy_params=position_policy_params,
        mode=payload.get("mode", "position"),
        holding_days=int(payload.get("holding_days", 5)),
        asset_type=payload.get("asset_type", "stock"),
        minute_fill=bool(payload.get("minute_fill", False)),
        regime_filter=regime_filter,
        price_basis=payload.get("price_basis", "qfq"),
        snapshot=snapshot_ref,
        entry_filters=entry_filters,
        filter_data_version=payload.get("filter_data_version"),
    )
    return cfg, snapshot_ref is not None


def _build_robust_config(payload: dict[str, Any]) -> Any:
    from app.backtest.guards import validate_primary_objective
    from app.backtest.robust_optimizer import RobustOptimizeConfig, split_validation_windows

    objective = payload.get("objective", "sortino")
    try:
        validate_primary_objective(objective)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    start_date, end_date = _resolve_dates(payload.get("start"), payload.get("end"), FACTOR_DEFAULT_DAYS)
    try:
        split_validation_windows(start_date, end_date, int(payload.get("k_segments", 4)))
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    grid = _parse_json(payload.get("param_grid"), label="param_grid")
    if not isinstance(grid, dict) or not grid:
        raise HTTPException(400, "param_grid 必须是非空的参数网格对象")
    return RobustOptimizeConfig(
        strategy_id=payload["strategy_id"],
        symbols=_symbol_list(payload.get("symbols")),
        start=start_date,
        end=end_date,
        param_grid=grid,
        objective=objective,
        direction=payload.get("direction") or None,
        k_segments=int(payload.get("k_segments", 4)),
        min_trades_total=int(payload.get("min_trades_total", 30)),
        stage2_top_n=int(payload.get("stage2_top_n", 20)),
        max_workers=int(payload.get("max_workers", 4)),
        matrix_cache_max_mb=int(payload.get("matrix_cache_max_mb", 512)),
        base_params=_parse_json(payload.get("params"), default={}, label="params") or {},
        overrides=_parse_json(payload.get("overrides"), label="overrides"),
        backtest_kwargs=_opt_backtest_kwargs(payload),
    )


def _build_walkforward_config(payload: dict[str, Any]) -> Any:
    from app.backtest.guards import validate_primary_objective
    from app.backtest.walkforward import WalkForwardConfig

    objective = payload.get("objective", "sortino")
    try:
        validate_primary_objective(objective)
    except ValueError as e:
        raise HTTPException(400, str(e)) from e
    start_date, end_date = _resolve_dates(payload.get("start"), payload.get("end"), STRATEGY_DEFAULT_DAYS)
    grid = _parse_json(payload.get("param_grid"), label="param_grid")
    if not isinstance(grid, dict) or not grid:
        raise HTTPException(400, "param_grid 必须是非空的参数网格对象")
    return WalkForwardConfig(
        strategy_id=payload["strategy_id"],
        symbols=_symbol_list(payload.get("symbols")),
        start=start_date,
        end=end_date,
        param_grid=grid,
        objective=objective,
        direction=payload.get("direction") or None,
        train_days=int(payload.get("train_days", 252)),
        test_days=int(payload.get("test_days", 63)),
        step_days=int(payload.get("step_days", 63)),
        max_workers=int(payload.get("max_workers", 4)),
        matrix_cache_max_mb=int(payload.get("matrix_cache_max_mb", 512)),
        base_params=_parse_json(payload.get("params"), default={}, label="params") or {},
        overrides=_parse_json(payload.get("overrides"), label="overrides"),
        backtest_kwargs=_opt_backtest_kwargs(payload),
    )


def _encode_config(kind: str, cfg: Any) -> dict[str, Any]:
    from app.backtest.worker import encode_backtest_config, make_worker_task

    task = make_worker_task(
        "backtest" if kind == "strategy" else kind,
        settings.data_dir,
        cfg,
    )
    return task["config"]


def _request_key(kind: str, config_snapshot: dict[str, Any]) -> str:
    canonical = json.dumps(config_snapshot, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256((kind + "|" + canonical).encode("utf-8")).hexdigest()[:20]
    prefix = {"strategy": "bt", "robust_optimize": "ro", "walkforward": "wf"}[kind]
    return f"{prefix}_{digest}"


# ── scheduler ───────────────────────────────────────────────────────────

def _persist_profile(data: dict[str, Any]) -> None:
    """任务终态回写策略档案; 档案写入失败不影响回测主流程。"""
    try:
        strategy_profile.record_job(data)
    except Exception:  # noqa: BLE001
        logger.exception("write strategy profile failed for job %s", data.get("id"))


def _run_job(job: dict[str, Any], store: BacktestJobStore) -> None:
    from app.backtest.worker import make_worker_task, run_worker_task
    from app.services.heavy_job_limiter import (
        HeavyJobCancelledError,
        shared_heavy_job_limiter,
    )

    job_id = job["id"]
    kind = job["kind"]
    cancel_event = _cancel_event_for(job_id)
    # If cancel arrived before start, honour it.
    if cancel_event.is_set():
        with store.transaction(job_id) as data:
            data["state"] = "cancelled"
            data["error"] = "任务已取消"
            data["finished_at"] = _now()
        return
    started = time.monotonic()
    try:
        with shared_heavy_job_limiter.slot("normal", cancel_event=cancel_event):
            task = make_worker_task(
                "backtest" if kind == "strategy" else kind,
                Path(settings.data_dir),
                _rebuild_config(kind, job["config"]),
            )
            workload.record("backtest.task", "executed")
            pending: list[dict[str, Any]] = []

            def _progress(msg: dict[str, Any]) -> None:
                pending.append(msg)
                if len(pending) >= 8:
                    store.append_progress(job_id, pending)
                    pending.clear()

            result = run_worker_task(task, _progress, cancel_event)
            if pending:
                store.append_progress(job_id, pending)
        # data revision guard: pin check
        error = result.get("error") if isinstance(result, dict) else getattr(result, "error", None)
        revisions = job.get("data_revisions") or {}
        if revisions and revisions != _daily_data_revisions():
            error = "日K数据已修正, 请重新运行计算"
        if error == "cancelled" or cancel_event.is_set():
            with store.transaction(job_id) as data:
                data["state"] = "cancelled"
                data["error"] = "任务已取消"
                data["finished_at"] = _now()
                data["duration_ms"] = int((time.monotonic() - started) * 1000)
        elif error:
            with store.transaction(job_id) as data:
                data["state"] = "failed"
                data["error"] = str(error)
                data["finished_at"] = _now()
                data["duration_ms"] = int((time.monotonic() - started) * 1000)
            _persist_profile(data)
        else:
            result = _json_safe(result)
            result_path = store.write_result(job_id, result)
            with store.transaction(job_id) as data:
                data["state"] = "succeeded"
                data["result_path"] = result_path
                data["metrics"] = _extract_metrics(result)
                data["finished_at"] = _now()
                data["duration_ms"] = int((time.monotonic() - started) * 1000)
            _persist_profile(data)
            workload.record("backtest.task", "completed")
    except HeavyJobCancelledError:
        with store.transaction(job_id) as data:
            data["state"] = "cancelled"
            data["error"] = "任务已取消"
            data["finished_at"] = _now()
            data["duration_ms"] = int((time.monotonic() - started) * 1000)
    except Exception as exc:
        # Worker 在启动阶段被取消时抛的是 BacktestWorkerError(5s 宽限期到强制终止),
        # 而非 HeavyJobCancelledError; 只要取消事件已置位就归为 cancelled。
        if cancel_event.is_set():
            logger.info("backtest job %s cancelled during worker run", job_id)
            with store.transaction(job_id) as data:
                data["state"] = "cancelled"
                data["error"] = "任务已取消"
                data["finished_at"] = _now()
                data["duration_ms"] = int((time.monotonic() - started) * 1000)
        else:
            logger.exception("backtest job %s failed", job_id)
            with store.transaction(job_id) as data:
                data["state"] = "failed"
                data["error"] = str(exc)
                data["finished_at"] = _now()
                data["duration_ms"] = int((time.monotonic() - started) * 1000)
            _persist_profile(data)
            workload.record("backtest.task", "failed")
    finally:
        with _cancel_lock:
            _cancel_events.pop(job_id, None)


def _now() -> str:
    from datetime import UTC, datetime
    return datetime.now(UTC).isoformat()


def _rebuild_config(kind: str, snapshot: dict[str, Any]) -> Any:
    from app.backtest.worker import (
        _decode_backtest_config,
        _decode_robust_config,
        _decode_walkforward_config,
    )
    decoder = {
        "strategy": _decode_backtest_config,
        "robust_optimize": _decode_robust_config,
        "walkforward": _decode_walkforward_config,
    }[kind]
    return decoder(snapshot)


def _extract_metrics(result: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {}
    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    keys = ("total_return", "annual_return", "sharpe", "max_drawdown", "n_trades", "win_rate")
    metrics = {k: stats[k] for k in keys if k in stats}
    for k in ("best_score", "n_combinations", "n_completed", "elapsed_ms"):
        if k in result:
            metrics[k] = result[k]
    return _json_safe(metrics)


def _owner_loop() -> None:
    global _store
    store = get_store()
    while not _stop_event.is_set():
        try:
            job = store.next_queued()
            if job is None:
                _stop_event.wait(1.0)
                continue
            _run_job(job, store)
            store.cleanup()
        except Exception:
            logger.exception("backtest job owner loop error")
            _stop_event.wait(1.0)


def start_owner() -> None:
    """Start the single owner thread if this process holds the owner lock."""
    global _owner_lock_stream, _owner_thread, _store
    _store = get_store()
    _store.recover_interrupted()
    lock_path = Path(settings.data_dir) / "backtest_jobs" / ".owner.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    stream = lock_path.open("a+b")
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        logger.info("backtest job owner lock held by another process; scheduler disabled here")
        return
    _owner_lock_stream = stream
    os.set_inheritable(stream.fileno(), False)
    _stop_event.clear()
    _owner_thread = threading.Thread(target=_owner_loop, name="backtest-job-owner", daemon=True)
    _owner_thread.start()
    logger.info("backtest job owner started")


def shutdown_owner() -> None:
    global _owner_lock_stream, _owner_thread
    _stop_event.set()
    if _owner_thread and _owner_thread.is_alive():
        _owner_thread.join(timeout=5.0)
    if _owner_lock_stream is not None:
        try:
            fcntl.flock(_owner_lock_stream.fileno(), fcntl.LOCK_UN)
        finally:
            _owner_lock_stream.close()
            _owner_lock_stream = None


# ── API endpoints ───────────────────────────────────────────────────────

class SubmitBody(BaseModel):
    kind: str
    config: dict[str, Any]
    force: bool = False


@router.post("/submit")
def submit(body: SubmitBody, request: Request):
    admit_request(request, COOKIE_NAME)
    if body.kind not in KINDS:
        raise HTTPException(400, f"未知任务类型: {body.kind}")
    payload = body.config
    if not payload.get("strategy_id"):
        raise HTTPException(400, "strategy_id 必填")
    pinned_daily = False
    if body.kind == "strategy":
        cfg, pinned_daily = _build_strategy_config(payload)
    elif body.kind == "robust_optimize":
        cfg = _build_robust_config(payload)
    else:
        cfg = _build_walkforward_config(payload)
    snapshot = _encode_config(body.kind, cfg)
    request_key = _request_key(body.kind, snapshot)

    store = get_store()
    existing = store.find_request(request_key)
    if existing and (not body.force or existing["state"] in ACTIVE):
        return {"job_id": existing["id"], "status": existing["state"], "reused": True}

    revisions = {} if pinned_daily else _daily_data_revisions()
    if body.force and existing:
        # create a fresh job: vary key so the unique constraint allows a new row
        request_key = _request_key(body.kind, snapshot) + f"|force={int(time.time() * 1000)}"
    job = store.create(
        request_key=request_key,
        kind=body.kind,
        config=snapshot,
        data_revisions=revisions,
    )
    return {"job_id": job["id"], "status": job["state"], "reused": False}


def _public_job(job: dict[str, Any]) -> dict[str, Any]:
    cfg = job.get("config") or {}
    return {
        "job_id": job["id"],
        "kind": job["kind"],
        "status": job["state"],
        "strategy_id": cfg.get("strategy_id"),
        "start": cfg.get("start"),
        "end": cfg.get("end"),
        "mode": cfg.get("mode"),
        "objective": cfg.get("objective"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "duration_ms": job.get("duration_ms"),
        "error": job.get("error"),
        "metrics": job.get("metrics"),
        "progress_count": len(job.get("progress") or []),
        "has_result": bool(job.get("result_path")),
    }


@router.get("/list")
def list_jobs(
    request: Request,
    kind: str | None = None,
    status: str | None = None,
    strategy: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 100,
):
    if kind and kind not in KINDS:
        raise HTTPException(400, f"未知任务类型: {kind}")
    store = get_store()
    jobs = store.list(kind=kind, status=status, strategy=strategy,
                      date_from=date_from, date_to=date_to, limit=limit)
    return {"jobs": [_public_job(j) for j in jobs], "total": len(jobs)}


@router.get("/{job_id}")
def get_job(job_id: str, request: Request):
    job = get_store().get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    return {**_public_job(job), "progress": job.get("progress") or []}


@router.get("/{job_id}/result")
def get_result(job_id: str, request: Request):
    store = get_store()
    job = store.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    if job["state"] != "succeeded":
        raise HTTPException(409, f"任务尚未成功完成 (状态: {job['state']})")
    result = store.read_result(job_id)
    if result is None:
        raise HTTPException(404, "结果存档不存在")
    payload = json.dumps(result, ensure_ascii=False, default=str).encode("utf-8")
    return Response(content=payload, media_type="application/json")


@router.post("/{job_id}/cancel")
def cancel_job(job_id: str, request: Request):
    store = get_store()
    job = store.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    if job["state"] not in ACTIVE:
        return {"ok": False, "message": "任务不在运行状态"}
    ok = store.mark_cancel_requested(job_id)
    if ok:
        _cancel_event_for(job_id).set()
    return {"ok": ok}


@router.post("/{job_id}/retry")
def retry_job(job_id: str, request: Request):
    admit_request(request, COOKIE_NAME)
    store = get_store()
    job = store.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    if job["state"] in ACTIVE:
        raise HTTPException(409, "任务正在运行, 无法重跑")
    # replay with same config + force key
    request_key = job["request_key"].split("|force=")[0] + f"|force={int(time.time() * 1000)}"
    new_job = store.create(
        request_key=request_key,
        kind=job["kind"],
        config=job["config"],
        data_revisions=_daily_data_revisions(),
    )
    return {"job_id": new_job["id"], "status": new_job["state"], "reused": False}


@router.delete("/{job_id}")
def delete_job(job_id: str, request: Request):
    store = get_store()
    job = store.get(job_id)
    if not job:
        raise HTTPException(404, "任务不存在")
    if job["state"] in ACTIVE:
        raise HTTPException(409, "运行中的任务无法删除, 请先取消")
    deleted = store.delete(job_id)
    return {"ok": deleted}
