"""Persisted baseline metrics for strategy ranking.

A baseline is a whole-market, default-parameter backtest of one strategy over a
fixed window.  Baselines are written when an MCP strategy research job finishes
and are only reused while the daily data revisions and strategy definition match.
"""
from __future__ import annotations

import json
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

from app.services.fs_utils import atomic_write_text

_LOCK = threading.RLock()
METRIC_KEYS = (
    "total_return", "annual_return", "sharpe", "max_drawdown", "win_rate",
    "n_trades", "n_days", "sortino", "calmar", "profit_factor",
)
MIN_SAMPLE_TRADES = 10


def _path(data_dir: Path | str) -> Path:
    return Path(data_dir) / "user_data" / "strategy_baselines.json"


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def baseline_key(strategy_id: str, start: str, end: str, universe: str = "all") -> str:
    return f"{strategy_id}|{start}|{end}|{universe}"


def metrics_from_stats(stats: Any) -> dict[str, Any]:
    if not isinstance(stats, dict):
        return {}
    out: dict[str, Any] = {}
    for key in METRIC_KEYS:
        value = stats.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            out[key] = value
    return out


def load_baselines(data_dir: Path | str) -> dict[str, dict[str, Any]]:
    path = _path(data_dir)
    with _LOCK:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return {}
        baselines = raw.get("baselines") if isinstance(raw, dict) else None
        return baselines if isinstance(baselines, dict) else {}


def record_baseline(
    data_dir: Path | str, *, strategy_id: str, start: str, end: str, metrics: dict[str, Any],
    params: dict[str, Any] | None, job_id: str, data_revisions: dict[str, str] | None,
    strategy_digest: str | None, universe: str = "all",
) -> None:
    if not strategy_id or not start or not end:
        return
    path = _path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    key = baseline_key(strategy_id, start, end, universe)
    clean_metrics = metrics_from_stats(metrics)
    with _LOCK:
        state: dict[str, Any]
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            state = raw if isinstance(raw, dict) else {}
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            state = {}
        baselines = state.get("baselines")
        if not isinstance(baselines, dict):
            baselines = {}
        baselines[key] = {
            "strategy_id": strategy_id,
            "window": {"start": start, "end": end},
            "universe": universe,
            "metrics": clean_metrics,
            "params": params or {},
            "job_id": job_id,
            "data_revisions": data_revisions or {},
            "strategy_digest": strategy_digest,
            "updated_at": _now(),
        }
        state = {"version": 1, "baselines": baselines}
        atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=1))
