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
import sqlite3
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
    AGENT_RESEARCH_KIND,
    MCP_RESEARCH_KIND,
    KINDS,
    FORMAL_KEY_PREFIX,
    RESEARCH_KEY_PREFIX,
    SIGNAL_JOB_KINDS,
    STRATEGY_ASSESSMENT_KEY_PREFIX,
    TERMINAL,
    BacktestJobError,
    BacktestJobStore,
)
from app.services.engine_jobs.daily_snapshot import DailySnapshotRef
from app.services import strategy_profile
from app.services.performance_queue import PerformanceQueue, ResearchConflictError, verify_dependencies
from app.services.performance_strategy_jobs import FORMAL_INPUT, strategy_assessment_sequence
from app.services.workload import admit_request, workload

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/backtest-jobs", tags=["backtest-jobs"])

FACTOR_DEFAULT_DAYS = 180
STRATEGY_DEFAULT_DAYS = 365 * 3
BACKTEST_MAX_SERVER_DAYS = 186
# 任务已入队等重任务槽位时不该因为排在重任务后面就失败：等待期间可随时取消，
# 只有真正的前置任务卡死才需要人工介入，因此给足等待时间而不是沿用 120s 默认值。
SLOT_WAIT_TIMEOUT_S = 1800

# ── shared singleton state (module level) ──────────────────────────────
_store: BacktestJobStore | None = None
_owner_lock_stream = None
_owner_thread: threading.Thread | None = None
_owner_has_research = False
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
        audit_future_leak=payload.get("audit_future_leak") is not False,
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
    snapshot = task["config"]
    if kind == "strategy" and snapshot.get("research_strategy") is None:
        snapshot.pop("research_strategy", None)
        if snapshot.get("entry_signal_logic") == "or":
            snapshot.pop("entry_signal_logic", None)
    return snapshot


def _request_key(kind: str, config_snapshot: dict[str, Any]) -> str:
    canonical = json.dumps(config_snapshot, sort_keys=True, ensure_ascii=False, default=str)
    digest = hashlib.sha256((kind + "|" + canonical).encode("utf-8")).hexdigest()[:20]
    prefix = {"strategy": "bt", "robust_optimize": "ro", "walkforward": "wf"}[kind]
    return f"{prefix}_{digest}"


# ── scheduler ───────────────────────────────────────────────────────────

def _persist_profile(data: dict[str, Any]) -> None:
    """任务终态回写策略档案; 档案写入失败不影响回测主流程。"""
    if (data.get("kind") in SIGNAL_JOB_KINDS
            or data.get("kind") == MCP_RESEARCH_KIND
            or data.get("request_key", "").startswith(STRATEGY_ASSESSMENT_KEY_PREFIX)
            or (data.get("request_key", "").startswith(RESEARCH_KEY_PREFIX)
                and not data["request_key"].startswith(FORMAL_KEY_PREFIX))):
        return
    try:
        strategy_profile.record_job(data)
    except Exception:  # noqa: BLE001
        logger.exception("write strategy profile failed for job %s", data.get("id"))


_BATCH_DELTA_KEYS = (
    "total_return", "annual_return", "sharpe", "max_drawdown", "win_rate",
    "n_trades", "calmar", "sortino", "profit_factor",
)


def _batch_metrics(result: dict[str, Any]) -> dict[str, Any]:
    from app.services.research_strategy_baselines import metrics_from_stats

    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    metrics = metrics_from_stats(stats)
    elapsed = result.get("elapsed_ms")
    if isinstance(elapsed, (int, float)) and not isinstance(elapsed, bool):
        metrics["elapsed_ms"] = elapsed
    return _json_safe(metrics)


def _metric_delta(metrics: dict[str, Any], baseline: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(baseline, dict):
        return None
    delta: dict[str, Any] = {}
    for key in _BATCH_DELTA_KEYS:
        left, right = metrics.get(key), baseline.get(key)
        if (isinstance(left, (int, float)) and not isinstance(left, bool)
                and isinstance(right, (int, float)) and not isinstance(right, bool)):
            delta[key] = left - right
    return _json_safe(delta)


def _run_strategy_batch_job(config: dict[str, Any], progress_cb, cancel_event) -> dict[str, Any]:
    """Evaluate a frozen candidate batch in one job (and optional holdout validation)."""
    import math

    from app.backtest.worker import make_worker_task, run_worker_task
    from app.config import settings

    started = time.monotonic()
    batch = config.get("batch") or {}
    entries = batch.get("entries") or []
    objective = batch.get("objective") or "sharpe"
    total = len(entries)
    rows: list[dict[str, Any]] = []
    results_by_index: dict[int, dict[str, Any]] = {}

    def run_one(encoded_config: dict[str, Any]) -> dict[str, Any]:
        task = make_worker_task(
            "backtest", Path(settings.data_dir), _rebuild_config("strategy", encoded_config),
        )
        return run_worker_task(task, None, cancel_event)

    for index, entry in enumerate(entries):
        if cancel_event.is_set():
            return {"error": "cancelled"}
        progress_cb({
            "stage": "candidates", "index": index + 1, "total": total,
            "params": entry.get("params"), "is_baseline": bool(entry.get("is_baseline")),
        })
        error = None
        result: dict[str, Any] | None = None
        try:
            result = run_one(entry["config"])
            if isinstance(result, dict):
                error = result.get("error")
        except Exception as exc:  # noqa: BLE001 — a candidate failure is recorded per row
            if cancel_event.is_set():
                return {"error": "cancelled"}
            error = str(exc)
        if cancel_event.is_set():
            return {"error": "cancelled"}
        if error or not isinstance(result, dict):
            rows.append({
                "index": index, "params": entry.get("params"),
                "is_baseline": bool(entry.get("is_baseline")),
                "status": "failed", "metrics": {}, "delta_vs_baseline": None,
                "rank": None, "error": str(error or "回测未返回结果"),
            })
            continue
        rows.append({
            "index": index, "params": entry.get("params"),
            "is_baseline": bool(entry.get("is_baseline")),
            "status": "succeeded", "metrics": _batch_metrics(result),
            "delta_vs_baseline": None, "rank": None, "error": None,
        })
        results_by_index[index] = result

    succeeded = [row for row in rows if row["status"] == "succeeded"]
    if not succeeded:
        detail = "; ".join(f"#{row['index']}: {row.get('error')}" for row in rows[:3])
        return {"error": f"所有候选回测均失败: {detail}"}
    baseline_row = next((row for row in rows if row["is_baseline"]), None)
    baseline_metrics = (
        baseline_row["metrics"]
        if baseline_row is not None and baseline_row["status"] == "succeeded" else None
    )
    if baseline_metrics is not None:
        for row in rows:
            if row["status"] == "succeeded":
                row["delta_vs_baseline"] = _metric_delta(row["metrics"], baseline_metrics)

    def score(row: dict[str, Any]):
        value = row["metrics"].get(objective)
        return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None

    ranked = sorted(succeeded, key=lambda row: (
        score(row) is None, -(score(row) or 0.0), row["index"],
    ))
    for rank, row in enumerate(ranked, 1):
        row["rank"] = rank
    selected = ranked[0]

    validation_rows: list[dict[str, Any]] = []
    validation_summary: dict[str, Any] | None = None
    validation = batch.get("validation")
    if isinstance(validation, dict) and validation.get("start") and validation.get("end"):
        top_k = int(validation.get("top_k") or 1)
        candidates_ranked = [row for row in ranked if not row["is_baseline"]]
        targets = list((candidates_ranked or ranked)[:top_k])
        # 复核基线与主区间结果无关：主区间基线失败时仍须在留出区间单独评估基线，
        # 否则 beats_baseline 缺失且预算与实际上报不一致。
        if (baseline_row is not None
                and all(row["index"] != baseline_row["index"] for row in targets)):
            targets.append(baseline_row)
        for position, row in enumerate(targets):
            if cancel_event.is_set():
                return {"error": "cancelled"}
            progress_cb({
                "stage": "validation", "index": position + 1, "total": len(targets),
                "params": row["params"], "is_baseline": row["is_baseline"],
            })
            validation_config = dict(entries[row["index"]]["config"])
            validation_config["start"] = str(validation["start"])
            validation_config["end"] = str(validation["end"])
            error = None
            vres: dict[str, Any] | None = None
            try:
                vres = run_one(validation_config)
                if isinstance(vres, dict):
                    error = vres.get("error")
            except Exception as exc:  # noqa: BLE001 — record holdout failure per row
                if cancel_event.is_set():
                    return {"error": "cancelled"}
                error = str(exc)
            if cancel_event.is_set():
                return {"error": "cancelled"}
            if error or not isinstance(vres, dict):
                validation_rows.append({
                    "index": row["index"], "params": row["params"],
                    "is_baseline": row["is_baseline"], "status": "failed",
                    "metrics": {}, "vs_baseline": None, "vs_main": None,
                    "error": str(error or "回测未返回结果"),
                })
                continue
            vmetrics = _batch_metrics(vres)
            validation_rows.append({
                "index": row["index"], "params": row["params"],
                "is_baseline": row["is_baseline"], "status": "succeeded",
                "metrics": vmetrics, "vs_baseline": None,
                "vs_main": (_metric_delta(vmetrics, row["metrics"])
                            if row["status"] == "succeeded" else None),
                "error": None,
            })
        validation_baseline = next((
            row for row in validation_rows
            if row["is_baseline"] and row["status"] == "succeeded"
        ), None)
        if validation_baseline is not None:
            for row in validation_rows:
                if row["status"] == "succeeded":
                    row["vs_baseline"] = _metric_delta(row["metrics"], validation_baseline["metrics"])
        selected_validation = next(
            (row for row in validation_rows if row["index"] == selected["index"]), None,
        )
        selected_score = (
            selected_validation["metrics"].get(objective)
            if selected_validation is not None and selected_validation["status"] == "succeeded" else None
        )
        baseline_score = (
            validation_baseline["metrics"].get(objective)
            if validation_baseline is not None else None
        )
        numeric = (lambda value: isinstance(value, (int, float)) and not isinstance(value, bool))
        beats = None
        if numeric(selected_score) and numeric(baseline_score):
            beats = bool(selected_score > baseline_score)
        validation_summary = {
            "window": {"start": str(validation["start"]), "end": str(validation["end"])},
            "top_k": top_k,
            "selected_index": selected["index"],
            "selected_params": selected["params"],
            "objective": objective,
            "selected_score": selected_score if numeric(selected_score) else None,
            "baseline_score": baseline_score if numeric(baseline_score) else None,
            "beats_baseline": beats,
            "selected_status": (
                selected_validation["status"] if selected_validation is not None else "not_run"
            ),
        }

    selected_result = results_by_index[selected["index"]]
    archive = dict(selected_result)
    archive["config"] = selected_result.get("config") or entries[selected["index"]]["config"]
    archive["stats"] = selected_result.get("stats") or {}
    archive["elapsed_ms"] = round((time.monotonic() - started) * 1000, 1)
    archive["batch"] = True
    archive["objective"] = objective
    archive["candidates"] = rows
    archive["baseline"] = ({
        "index": baseline_row["index"], "params": baseline_row["params"],
        "status": baseline_row["status"], "metrics": baseline_row["metrics"],
        "rank": baseline_row["rank"],
    } if baseline_row is not None else None)
    archive["recommendation"] = {
        "index": selected["index"], "params": selected["params"],
        "is_baseline": selected["is_baseline"], "objective": objective,
        "score": score(selected), "rank": selected["rank"],
        "metrics": selected["metrics"], "delta_vs_baseline": selected["delta_vs_baseline"],
        "validation": validation_summary,
    }
    archive["validation"] = validation_rows
    archive["validation_summary"] = validation_summary
    return archive


def _record_mcp_research_baselines(
    store: BacktestJobStore, job: dict[str, Any], config: dict[str, Any], result: dict[str, Any],
) -> None:
    """Persist default-parameter whole-market baseline metrics for ranking."""
    from app.services.research_strategy_baselines import metrics_from_stats, record_baseline

    request = config.get("request") or {}
    if not isinstance(request, dict) or request.get("symbols") is not None:
        return
    start, end = request.get("start"), request.get("end")
    if not start or not end:
        return
    data_dir = store.root.parent
    revisions = job.get("data_revisions") or {}
    digest = config.get("strategy_digest")
    if config.get("batch"):
        entries = (config.get("batch") or {}).get("entries") or []
        rows = result.get("candidates") or []
        for entry, row in zip(entries, rows):
            if not entry.get("is_baseline") or row.get("status") != "succeeded":
                continue
            record_baseline(
                data_dir, strategy_id=config.get("strategy_id"), start=str(start), end=str(end),
                metrics=row.get("metrics") or {}, params=entry.get("params") or {},
                job_id=job["id"], data_revisions=revisions, strategy_digest=digest,
            )
        return
    if request.get("params"):
        return
    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    metrics = metrics_from_stats(stats)
    if not metrics:
        return
    record_baseline(
        data_dir, strategy_id=config.get("strategy_id"), start=str(start), end=str(end),
        metrics=metrics, params={}, job_id=job["id"], data_revisions=revisions,
        strategy_digest=digest,
    )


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
        if job["request_key"].startswith(RESEARCH_KEY_PREFIX):
            PerformanceQueue(store).record_terminal_outcome(job_id)
        return
    started = time.monotonic()
    try:
        with shared_heavy_job_limiter.slot("normal", timeout=SLOT_WAIT_TIMEOUT_S,
                                           cancel_event=cancel_event):
            config = dict(job["config"])
            assessment_sequence = strategy_assessment_sequence(job["request_key"])
            initial_check = config.pop(FORMAL_INPUT, None) if assessment_sequence is not None else None
            if initial_check is not None:
                from app.services.formal_performance_plans import verify_initial_check_dependencies

                verify_initial_check_dependencies(Path(settings.data_dir), initial_check)
            locked = None
            formal = job["request_key"].startswith(FORMAL_KEY_PREFIX)
            if job["request_key"].startswith(RESEARCH_KEY_PREFIX) and kind not in SIGNAL_JOB_KINDS:
                queue = PerformanceQueue(store)
                locked = queue.formal_for_job(job_id) if formal else queue.locked_for_job(job_id)
                if config != locked["config"]:
                    raise ResearchConflictError("任务输入与已确认研究计划不一致")
                verify_dependencies(Path(settings.data_dir), locked["dependencies"])
            workload.record("backtest.task", "executed")
            pending: list[dict[str, Any]] = []

            def _progress(msg: dict[str, Any]) -> None:
                pending.append(msg)
                if len(pending) >= 8 or msg.get("stage") in ("candidates", "validation"):
                    store.append_progress(job_id, pending)
                    pending.clear()

            if kind == MCP_RESEARCH_KIND and (config or {}).get("batch"):
                result = _run_strategy_batch_job(config, _progress, cancel_event)
            else:
                worker_kind = "backtest" if kind in ("strategy", MCP_RESEARCH_KIND) else kind
                source_kind = "strategy" if kind == MCP_RESEARCH_KIND else kind
                worker_config = config["backtest"] if kind == MCP_RESEARCH_KIND else config
                task = make_worker_task(
                    worker_kind,
                    Path(settings.data_dir),
                    worker_config if kind in SIGNAL_JOB_KINDS else _rebuild_config(source_kind, worker_config),
                )
                if kind == "signal_assessment":
                    task["signal_detail_path"] = str(store.signal_detail_path(job_id))
                if assessment_sequence is not None:
                    task["performance_strategy_version"] = assessment_sequence
                elif formal:
                    task["performance_strategy_version"] = locked["sequence"]
                if locked is not None and "local_inputs" in locked:
                    task["local_research"] = locked
                result = run_worker_task(task, _progress, cancel_event)
            if pending:
                store.append_progress(job_id, pending)
            if locked is not None and not cancel_event.is_set():
                verify_dependencies(Path(settings.data_dir), locked["dependencies"])
            if initial_check is not None and not cancel_event.is_set():
                verify_initial_check_dependencies(Path(settings.data_dir), initial_check)
        # data revision guard: pin check
        error = result.get("error") if isinstance(result, dict) else getattr(result, "error", None)
        if not error and (locked is not None or assessment_sequence is not None):
            stats = result.get("stats", {}) if isinstance(result, dict) else {}
            valid_full_report = isinstance(stats, dict) and (
                stats.get("mode"), stats.get("full_kind"),
            ) == ("full", "candidate_execution")
            if not valid_full_report:
                error = "策略初检未返回全量独立执行报告"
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
                if data["state"] == "cancelling" or cancel_event.is_set():
                    data["state"] = "cancelled"
                    data["error"] = "任务已取消"
                else:
                    data["state"] = "succeeded"
                    data["result_path"] = result_path
                    if kind in SIGNAL_JOB_KINDS:
                        from app.services.performance_signals import signal_job_summary

                        data["metrics"] = signal_job_summary(kind, config, result)
                    else:
                        data["metrics"] = _extract_metrics(
                            result,
                            formal=formal,
                            strategy_assessment=assessment_sequence is not None,
                            initial_check=initial_check,
                        )
                data["finished_at"] = _now()
                data["duration_ms"] = int((time.monotonic() - started) * 1000)
            if data["state"] == "cancelled":
                store.result_path(job_id).unlink(missing_ok=True)
                return
            _persist_profile(data)
            if kind == MCP_RESEARCH_KIND:
                try:
                    _record_mcp_research_baselines(store, data, config, result)
                except Exception:
                    logger.exception("record mcp research baseline failed for job %s", job_id)
            workload.record("backtest.task", "completed")
            if locked is not None and not formal:
                try:
                    PerformanceQueue(store).screen_batch(job_id)
                except Exception as exc:
                    try:
                        PerformanceQueue(store).record_screening_failure(job_id, exc)
                    except Exception:
                        logger.exception("研究筛选失败原因写入失败: %s", job_id)
                    logger.exception("研究报告已经保存，但候选筛选失败: %s", job_id)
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
        if job["request_key"].startswith(RESEARCH_KEY_PREFIX):
            try:
                PerformanceQueue(store).record_terminal_outcome(job_id)
            except Exception:
                logger.exception("研究任务终态记录失败: %s", job_id)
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


def _extract_metrics(
    result: dict[str, Any], *, formal: bool = False, strategy_assessment: bool = False,
    initial_check: dict | None = None,
) -> dict[str, Any]:
    if not isinstance(result, dict):
        return {}
    stats = result.get("stats") if isinstance(result.get("stats"), dict) else {}
    keys = ("total_return", "annual_return", "sharpe", "max_drawdown", "n_trades", "win_rate")
    if formal or strategy_assessment:
        from app.backtest.performance_selection import CORE

        keys = CORE
    metrics = {k: stats[k] for k in keys if k in stats}
    for k in ("best_score", "n_combinations", "n_completed", "elapsed_ms"):
        if k in result:
            metrics[k] = result[k]
    if initial_check is not None:
        from app.backtest.performance_selection import SelectionRules, evaluate_candidate

        evidence = evaluate_candidate(result, [], signal_count=1, rules=SelectionRules(**initial_check["rules"]))
        outcome = evidence["status"]
        metrics.update(research_only=False, outcome=outcome, checks=evidence["comparisons"],
                       data_sufficiency="insufficient" if outcome == "insufficient_evidence" else "verified")
    elif strategy_assessment:
        from app.services.performance_strategy_jobs import STRATEGY_ASSESSMENT_NOTICE

        metrics["data_sufficiency"] = "insufficient"
        metrics["research_only"] = True
        metrics["reason"] = STRATEGY_ASSESSMENT_NOTICE
    return _json_safe(metrics)


def cancel_mcp_research_job(job_id: str, subject: str, *, store=None) -> bool:
    """Cancel an MCP strategy research job for its owning subject."""
    store = store or get_store()
    job = store.get(job_id)
    if not job or job["kind"] != MCP_RESEARCH_KIND or (job.get("config") or {}).get("subject") != subject:
        raise BacktestJobError("NOT_FOUND", "研究任务不存在")
    ok = store.cancel_research_as_owner(job_id, subject)
    if ok:
        _cancel_event_for(job_id).set()
    return ok


def _owner_loop(signal_inputs=None, research_runner=None) -> None:
    global _store
    store = get_store()
    next_reconcile = 0.0
    while not _stop_event.is_set():
        try:
            if signal_inputs is not None and time.monotonic() >= next_reconcile:
                next_reconcile = time.monotonic() + 15
                try:
                    signal_inputs(store)
                except Exception:
                    logger.exception("标准信号初检对账失败")
            job = store.next_queued(research_enabled=research_runner is not None)
            if job is None:
                _stop_event.wait(1.0)
                continue
            if job["kind"] == AGENT_RESEARCH_KIND:
                research_runner(job, store)
            else:
                _run_job(job, store)
            store.cleanup()
        except Exception:
            logger.exception("backtest job owner loop error")
            _stop_event.wait(1.0)


def research_owner_ready() -> bool:
    thread = _owner_thread
    return bool(_owner_has_research and _owner_lock_stream is not None
                and not _stop_event.is_set() and thread is not None and thread.is_alive())


def start_owner(signal_inputs=None, *, research_runner=None) -> None:
    """Start the single owner thread if this process holds the owner lock."""
    global _owner_lock_stream, _owner_thread, _owner_has_research, _store
    _store = get_store()
    lock_path = Path(settings.data_dir) / "backtest_jobs" / ".owner.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    stream = lock_path.open("a+b")
    try:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        stream.close()
        logger.info("backtest job owner lock held by another process; scheduler disabled here")
        return
    try:
        _store.recover_interrupted()
        research_queue = PerformanceQueue(_store)
        research_queue.reconcile_terminal_outcomes()
        research_queue.reconcile_screening()
    except BaseException:
        stream.close()
        raise
    _owner_lock_stream = stream
    os.set_inheritable(stream.fileno(), False)
    _stop_event.clear()
    _owner_thread = threading.Thread(target=_owner_loop, args=(signal_inputs, research_runner), name="backtest-job-owner", daemon=True)
    try:
        _owner_thread.start()
    except BaseException:
        shutdown_owner()
        raise
    _owner_has_research = research_runner is not None
    logger.info("backtest job owner started")


def shutdown_owner() -> None:
    global _owner_lock_stream, _owner_thread, _owner_has_research
    _owner_has_research = False
    _stop_event.set()
    if _owner_thread and _owner_thread.is_alive():
        _owner_thread.join(timeout=5.0)
        if _owner_thread.is_alive():
            logger.warning("backtest job owner still running; retaining owner lock")
            return
    _owner_thread = None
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
    if "research_strategy" in payload or "entry_signal_logic" in payload:
        raise HTTPException(400, "研究态输入不能通过普通回测任务提交")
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


def _strategy_names(request: Request) -> dict[str, str]:
    """策略 id → 中文名。引擎未就绪时返回空表，调用方回退到 id。"""
    engine = getattr(request.app.state, "strategy_engine", None)
    if engine is None:
        return {}
    try:
        return {meta["id"]: str(meta.get("name") or meta["id"]) for meta in engine.list_strategies(include_research=True)}
    except Exception:  # noqa: BLE001 - 展示名不应影响任务列表
        logger.warning("读取策略名称失败，回退为策略 id", exc_info=True)
        return {}


def _display_name(cfg: dict[str, Any], names: dict[str, str] | None) -> str | None:
    """任务展示名：信号自带中文名优先，其次策略注册表中文名，最后原始 id。"""
    if cfg.get("name"):
        return str(cfg["name"])
    identifier = cfg.get("strategy_id") or cfg.get("signal_id")
    if not identifier:
        return None
    if names:
        return names.get(identifier, identifier)
    return identifier


def _job_window(cfg: dict[str, Any]) -> tuple[Any, Any]:
    """任务区间：策略任务直接读 start/end，信号初检写在 baseline.calendar。

    信号初检/扫参的 config 没有 start/end，冻结基准把交易日序列放在
    baseline.calendar 里，取首尾即实际回测区间。MCP 研究任务的 config 是
    计划包装层，真实请求在 request 里。
    """
    request_cfg = cfg.get("request")
    if isinstance(request_cfg, dict) and request_cfg.get("start") and request_cfg.get("end"):
        return request_cfg.get("start"), request_cfg.get("end")
    start, end = cfg.get("start"), cfg.get("end")
    if start and end:
        return start, end
    baseline = cfg.get("baseline")
    calendar = baseline.get("calendar") if isinstance(baseline, dict) else None
    if isinstance(calendar, list) and calendar:
        return start or calendar[0], end or calendar[-1]
    return start, end


def _public_job(job: dict[str, Any], names: dict[str, str] | None = None) -> dict[str, Any]:
    cfg = job.get("config") or {}
    start, end = _job_window(cfg)
    return {
        "job_id": job["id"],
        "kind": job["kind"],
        "status": job["state"],
        "name": _display_name(cfg, names),
        "strategy_id": cfg.get("strategy_id") or cfg.get("signal_id"),
        "start": start,
        "end": end,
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
        **({"formal_assessment": True} if (job["request_key"].startswith(FORMAL_KEY_PREFIX) or (
            job["request_key"].startswith(STRATEGY_ASSESSMENT_KEY_PREFIX) and FORMAL_INPUT in cfg
        )) else {}),
        **({"performance_assessment": True} if job["request_key"].startswith(STRATEGY_ASSESSMENT_KEY_PREFIX) else {}),
        **({"research": True} if (job["kind"] == MCP_RESEARCH_KIND
                                  or job["request_key"].startswith(RESEARCH_KEY_PREFIX)) else {}),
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
    offset: int = 0,
):
    if kind and kind not in (*KINDS, *SIGNAL_JOB_KINDS, MCP_RESEARCH_KIND):
        raise HTTPException(400, f"未知任务类型: {kind}")
    store = get_store()
    names = _strategy_names(request)
    jobs, total = store.list_page(kind=kind, status=status, strategy=strategy,
                                  date_from=date_from, date_to=date_to,
                                  limit=limit, offset=offset, names=names)
    return {"jobs": [_public_job(j, names) for j in jobs], "total": total}


@router.get("/{job_id}")
def get_job(job_id: str, request: Request):
    job = get_store().get(job_id)
    if not job or job["kind"] == AGENT_RESEARCH_KIND:
        raise HTTPException(404, "任务不存在")
    return {**_public_job(job, _strategy_names(request)), "progress": job.get("progress") or []}


@router.get("/{job_id}/result")
def get_result(job_id: str, request: Request):
    store = get_store()
    job = store.get(job_id)
    if not job or job["kind"] == AGENT_RESEARCH_KIND:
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
    if not job or job["kind"] == AGENT_RESEARCH_KIND:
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
    if not job or job["kind"] == AGENT_RESEARCH_KIND:
        raise HTTPException(404, "任务不存在")
    if job["state"] in ACTIVE:
        raise HTTPException(409, "任务正在运行, 无法重跑")
    if job["kind"] == MCP_RESEARCH_KIND:
        # 重跑生成普通策略回测任务（使用研究任务冻结的回测配置快照）。
        snapshot = (job.get("config") or {}).get("backtest") or {}
        request_key = _request_key("strategy", snapshot) + f"|force={int(time.time() * 1000)}"
        new_job = store.create(
            request_key=request_key,
            kind="strategy",
            config=snapshot,
            data_revisions=_daily_data_revisions(),
        )
        return {"job_id": new_job["id"], "status": new_job["state"], "reused": False}
    if job["request_key"].startswith(STRATEGY_ASSESSMENT_KEY_PREFIX):
        from app.api.auth import require_management
        from app.services.performance_strategy_jobs import PerformanceStrategyJobs

        require_management(request)
        try:
            return PerformanceStrategyJobs(store).retry(job_id, data_revisions=_daily_data_revisions())
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
    if job['kind'] in SIGNAL_JOB_KINDS:
        from app.api.auth import require_management
        from app.services.performance_signals import SignalJobs

        require_management(request)
        try:
            verify_dependencies(Path(settings.data_dir), job['config']['baseline']['dependencies'])
            return SignalJobs(store).retry(job_id)
        except ResearchConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
    if job["request_key"].startswith(RESEARCH_KEY_PREFIX):
        from app.api.auth import require_management

        require_management(request)
        try:
            queue = PerformanceQueue(store)
            locked = (queue.formal_for_job(job_id) if job["request_key"].startswith(FORMAL_KEY_PREFIX)
                      else queue.locked_for_job(job_id))
            verify_dependencies(Path(settings.data_dir), locked["dependencies"])
            return queue.retry(job_id)
        except ResearchConflictError as exc:
            raise HTTPException(409, str(exc)) from exc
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
    if not job or job["kind"] == AGENT_RESEARCH_KIND:
        raise HTTPException(404, "任务不存在")
    if job["state"] in ACTIVE:
        raise HTTPException(409, "运行中的任务无法删除, 请先取消")
    if (job["request_key"].startswith(RESEARCH_KEY_PREFIX)
            or job["request_key"].startswith(STRATEGY_ASSESSMENT_KEY_PREFIX)):
        raise HTTPException(409, "研究任务是版本证据，不能从普通任务池删除")
    deleted = store.delete(job_id)
    return {"ok": deleted}
