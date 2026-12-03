"""策略表现档案服务 — 把历次回测/验证的关键指标沉淀到策略本体。

定位: 回测结果权威库是 backtest_jobs (全量明细 + gzip 回放); 本服务只维护
**按策略聚合的轻量快照** —— 历次 run 的指标摘要 + 派生 summary, 供策略列表
与档案卡片展示。指标只能来自回测/job 回写, 不提供手工录入指标的入口。

存储 ``data/user_data/strategy_profiles.json``:
  {"version": 1, "profiles": {
      "<strategy_id>": {
          "updated_at": iso,
          "runs": [ RunRecord, ... ],          # 最新在前, 封顶 MAX_RUNS
          "summary": Summary,                   # 派生, 由 runs 重算
          "note": str, "tags": [str, ...]
      }
  }}

RunRecord:
  {job_id, kind, status: "success"|"error", created_at, finished_at, duration_ms,
   window: {start, end}, scope: {mode, symbols}, metrics: {...},
   data_revisions: {...}, error: str|null}

Summary:
  {n_runs, n_success, n_trades_total, last, best_sharpe, best_return,
   first_at, last_at, sample_sufficient}
"""
from __future__ import annotations

import json
import logging
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from app.config import settings
from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

_LOCK = threading.RLock()

MAX_RUNS = 50
# 样本交易数低于该阈值时, 卡片提示「样本不足」(只标记, 不做评级)
MIN_TRADES_SAMPLE = 10

_METRIC_KEYS = (
    "total_return", "annual_return", "sharpe", "max_drawdown", "win_rate",
    "profit_factor", "n_trades", "expectancy", "benchmark_return", "excess",
)


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def _path() -> Path:
    p = settings.data_dir / "user_data" / "strategy_profiles.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    return p


def _empty_state() -> dict:
    return {"version": 1, "profiles": {}}


def _clean_metrics(raw: Any) -> dict[str, Any]:
    """指标白名单过滤, 仅保留有限数值/空值, 丢弃引擎内部杂项。"""
    if not isinstance(raw, dict):
        return {}
    out: dict[str, Any] = {}
    for key in _METRIC_KEYS:
        value = raw.get(key)
        if value is None:
            continue
        if isinstance(value, bool):
            continue
        if isinstance(value, (int, float)):
            out[key] = value
    return out


def _normalize_run(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict) or not isinstance(raw.get("job_id"), str):
        return None
    status = raw.get("status")
    if status not in ("success", "error"):
        return None
    window = raw.get("window") if isinstance(raw.get("window"), dict) else {}
    scope = raw.get("scope") if isinstance(raw.get("scope"), dict) else {}
    symbols = scope.get("symbols")
    return {
        "job_id": raw["job_id"],
        "kind": str(raw.get("kind") or "strategy"),
        "status": status,
        "created_at": str(raw.get("created_at") or "") or None,
        "finished_at": str(raw.get("finished_at") or "") or None,
        "duration_ms": raw.get("duration_ms") if isinstance(raw.get("duration_ms"), int) else None,
        "window": {
            "start": str(window.get("start") or "") or None,
            "end": str(window.get("end") or "") or None,
        },
        "scope": {
            "mode": str(scope.get("mode") or "") or None,
            "symbols": symbols if isinstance(symbols, list) else None,
        },
        "metrics": _clean_metrics(raw.get("metrics")),
        "data_revisions": raw.get("data_revisions") if isinstance(raw.get("data_revisions"), dict) else {},
        "error": str(raw["error"]) if raw.get("error") else None,
    }


def _metric(run: dict[str, Any], key: str) -> float | None:
    value = run.get("metrics", {}).get(key)
    return value if isinstance(value, (int, float)) else None


def _recompute_summary(profile: dict[str, Any]) -> dict[str, Any]:
    runs = profile.get("runs") or []
    success = [r for r in runs if r["status"] == "success"]
    n_trades_total = 0
    for run in success:
        n = _metric(run, "n_trades")
        if isinstance(n, (int, float)):
            n_trades_total += int(n)

    last = success[0] if success else None
    last_run = runs[0] if runs else None

    def best(key: str) -> dict[str, Any] | None:
        winner: dict[str, Any] | None = None
        best_value: float | None = None
        for run in success:
            value = _metric(run, key)
            if value is None:
                continue
            if best_value is None or value > best_value:
                best_value, winner = value, run
        if winner is None:
            return None
        return {"job_id": winner["job_id"], key: best_value}

    timestamps = [r.get("finished_at") or r.get("created_at") for r in runs if r.get("finished_at") or r.get("created_at")]
    return {
        "n_runs": len(runs),
        "n_success": len(success),
        "n_trades_total": n_trades_total,
        "last": last["metrics"] if last else None,
        "last_job_id": last["job_id"] if last else None,
        "last_status": last_run["status"] if last_run else None,
        "best_sharpe": best("sharpe"),
        "best_return": best("total_return"),
        "first_at": min(timestamps) if timestamps else None,
        "last_at": max(timestamps) if timestamps else None,
        "sample_sufficient": n_trades_total >= MIN_TRADES_SAMPLE,
    }


def _normalize_profile(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    runs = [run for run in (_normalize_run(item) for item in raw.get("runs") or []) if run]
    runs.sort(key=lambda r: r.get("finished_at") or r.get("created_at") or "", reverse=True)
    note = raw.get("note") if isinstance(raw.get("note"), str) else ""
    tags = [str(t) for t in (raw.get("tags") or []) if isinstance(t, str) and t]
    profile = {"updated_at": None, "runs": runs[:MAX_RUNS], "note": note, "tags": tags}
    profile["summary"] = _recompute_summary(profile)
    profile["updated_at"] = raw.get("updated_at") or profile["summary"].get("last_at")
    return profile


def _read() -> dict:
    p = _path()
    if not p.exists():
        return _empty_state()
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError("策略档案数据损坏，请检查 user_data/strategy_profiles.json") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("profiles"), dict):
        raise ValueError("策略档案结构非法")
    profiles: dict[str, dict] = {}
    for sid, value in raw["profiles"].items():
        if not isinstance(sid, str) or not sid:
            continue
        record = _normalize_profile(value)
        if record is not None:
            profiles[sid] = record
    return {"version": 1, "profiles": profiles}


def _write(state: dict) -> None:
    atomic_write_text(_path(), json.dumps(state, ensure_ascii=False, indent=2))


def list_profiles() -> dict[str, dict]:
    """全部策略档案 (摘要视图由 API 层 join 引擎信息)。"""
    with _LOCK:
        return _read()["profiles"]


def get_profile(strategy_id: str) -> dict[str, Any] | None:
    with _LOCK:
        return _read()["profiles"].get(strategy_id)


def record_run(
    strategy_id: str,
    *,
    kind: str,
    status: str,
    job_id: str,
    created_at: str | None = None,
    finished_at: str | None = None,
    duration_ms: int | None = None,
    window: dict[str, Any] | None = None,
    scope: dict[str, Any] | None = None,
    metrics: dict[str, Any] | None = None,
    data_revisions: dict[str, Any] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """追加一次回测记录并重算 summary。幂等: 同 job_id 覆盖旧记录。"""
    if not isinstance(strategy_id, str) or not strategy_id:
        raise ValueError("strategy_id 不能为空")
    if status not in ("success", "error"):
        raise ValueError(f"非法档案状态: {status!r}")
    run = _normalize_run({
        "job_id": job_id,
        "kind": kind,
        "status": status,
        "created_at": created_at or _now(),
        "finished_at": finished_at,
        "duration_ms": duration_ms,
        "window": window,
        "scope": scope,
        "metrics": metrics,
        "data_revisions": data_revisions,
        "error": error,
    })
    if run is None:
        raise ValueError("档案记录非法")

    with _LOCK:
        state = _read()
        profile = state["profiles"].setdefault(strategy_id, {
            "updated_at": None, "runs": [], "note": "", "tags": [],
        })
        runs = [r for r in profile.get("runs", []) if r["job_id"] != run["job_id"]]
        runs.insert(0, run)
        runs.sort(key=lambda r: r.get("finished_at") or r.get("created_at") or "", reverse=True)
        profile["runs"] = runs[:MAX_RUNS]
        profile["summary"] = _recompute_summary(profile)
        profile["updated_at"] = profile["summary"].get("last_at") or _now()
        _write(state)
        return profile


def record_job(job: dict[str, Any], *, metrics: dict[str, Any] | None = None) -> None:
    """从 backtest_jobs 任务记录回写档案。cancelled/排队/运行中任务跳过。"""
    config = job.get("config") or {}
    sid = config.get("strategy_id")
    if not isinstance(sid, str) or not sid:
        return
    state = job.get("state")
    if state not in ("succeeded", "failed"):
        return
    status = "success" if state == "succeeded" else "error"
    record_run(
        sid,
        kind=str(job.get("kind") or "strategy"),
        status=status,
        job_id=str(job["id"]),
        created_at=job.get("created_at"),
        finished_at=job.get("finished_at"),
        duration_ms=job.get("duration_ms") if isinstance(job.get("duration_ms"), int) else None,
        window={"start": config.get("start"), "end": config.get("end")},
        scope={"mode": config.get("mode"), "symbols": config.get("symbols")},
        metrics=metrics if metrics is not None else (job.get("metrics") or {}),
        data_revisions=job.get("data_revisions") or {},
        error=job.get("error"),
    )


def record_sync(
    strategy_id: str,
    *,
    config: dict[str, Any],
    result: Any = None,
    error: str | None = None,
    duration_ms: int | None = None,
) -> None:
    """同步回测路径回写 (旧 /strategy/run 接口; 异步任务走 record_job)。"""
    stats: Any = result.get("stats") if isinstance(result, dict) else getattr(result, "stats", None)
    metrics = _clean_metrics(stats) if isinstance(stats, dict) else {}
    status = "error" if error else "success"
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    record_run(
        strategy_id,
        kind="strategy",
        status=status,
        job_id=f"sync_{strategy_id}_{stamp}",
        finished_at=_now(),
        duration_ms=duration_ms,
        window={"start": config.get("start"), "end": config.get("end")},
        scope={"mode": config.get("mode"), "symbols": config.get("symbols")},
        metrics=metrics,
        data_revisions={},
        error=error,
    )


def remove_run(strategy_id: str, job_id: str) -> dict[str, Any]:
    with _LOCK:
        state = _read()
        profile = state["profiles"].get(strategy_id)
        if profile is None:
            raise KeyError(strategy_id)
        runs = [r for r in profile["runs"] if r["job_id"] != job_id]
        if len(runs) == len(profile["runs"]):
            raise KeyError(job_id)
        profile["runs"] = runs
        profile["summary"] = _recompute_summary(profile)
        _write(state)
        return profile


def set_note(strategy_id: str, note: str, tags: list[str] | None = None) -> dict[str, Any]:
    """人工备注/标签 (不涉及回测指标)。"""
    with _LOCK:
        state = _read()
        profile = state["profiles"].setdefault(strategy_id, {
            "updated_at": None, "runs": [], "note": "", "tags": [],
        })
        profile["note"] = note if isinstance(note, str) else ""
        if tags is not None:
            profile["tags"] = [str(t) for t in tags if isinstance(t, str) and t]
        profile["summary"] = _recompute_summary(profile)
        _write(state)
        return profile


def replace_all(profiles: dict[str, Any]) -> None:
    """备份恢复: 整体替换 (调用方先做结构校验)。"""
    normalized: dict[str, dict] = {}
    for sid, value in profiles.items():
        record = _normalize_profile(value)
        if record is not None:
            normalized[sid] = record
    with _LOCK:
        _write({"version": 1, "profiles": normalized})
