"""初检结果存储治理：明细清理（保留统计）与占用统计。

约定：
- 信号初检：统计摘要在 ``<job_id>.json.gz``，逐条触发在 ``<job_id>.signal-events.parquet``。
- 策略初检：统计与抽样交易明细都在 ``<job_id>.json.gz``。
清理只移除“逐条明细”（信号明细文件 / 策略结果里的 trades 数组），
统计结果（信号摘要、策略 stats / per_symbol_stats / 曲线 / jobs.metrics）永不删除。
"""
from __future__ import annotations

import gzip
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

# 每个对象默认保留最近 N 份完整初检明细；更早的只保留统计结果。
ASSESSMENT_KEEP_RESULTS = 3
STRATEGY_ASSESSMENT_KEY_PREFIX = "performance-strategy-assessment:"


def _loads(raw: Any) -> dict[str, Any]:
    if raw is None:
        return {}
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", "ignore")
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_json_gz(path: Path) -> dict[str, Any] | None:
    try:
        with gzip.open(path, "rb") as fh:
            data = json.loads(fh.read().decode("utf-8"))
    except (OSError, ValueError, EOFError):
        return None
    return data if isinstance(data, dict) else None


def _write_json_gz_atomic(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_name(path.name + ".prune.tmp")
    body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
    try:
        with gzip.open(tmp, "wb") as fh:
            fh.write(body)
        tmp.replace(path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def _strip_strategy_trades(path: Path) -> tuple[int, int] | None:
    """把结果文件里 trades 明细清空，统计相关字段原样保留；无明细可清时返回 None。"""
    if not path.exists():
        return None
    payload = _read_json_gz(path)
    if payload is None:
        return None
    trades = payload.get("trades")
    if not trades:
        return None
    before = path.stat().st_size
    payload["trades"] = []
    payload["trades_pruned"] = True
    # 明细已不在，抽样元数据不再成立，避免读取方误以为抽样样本仍存在。
    payload["trades_sampling"] = None
    _write_json_gz_atomic(path, payload)
    return before, path.stat().st_size


def _mark_detail_pruned(store, job_id: str) -> None:
    with store.connection() as db:
        row = db.execute("SELECT metrics FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not row or not row[0]:
            return
        metrics = _loads(row[0])
        if not metrics or metrics.get("detail_pruned"):
            return
        metrics["detail_pruned"] = True
        db.execute(
            "UPDATE jobs SET metrics=? WHERE id=?",
            (json.dumps(metrics, allow_nan=False, ensure_ascii=False), job_id),
        )
        db.commit()


def prune_legacy_unsampled_strategy_results(store) -> dict[str, Any]:
    """一次性清理存量未抽样策略初检明细：只清空 trades，保留全部统计字段。"""
    with store.connection() as db:
        rows = db.execute(
            """SELECT id, metrics FROM jobs
               WHERE kind='strategy' AND state='succeeded'
                 AND request_key LIKE ?""",
            (STRATEGY_ASSESSMENT_KEY_PREFIX + "%",),
        ).fetchall()
    pruned = 0
    freed = 0
    for job_id, metrics_raw in rows:
        metrics = _loads(metrics_raw)
        if metrics.get("detail_pruned"):
            continue
        path = store.result_path(job_id)
        payload = _read_json_gz(path) if path.exists() else None
        if payload is None:
            continue
        if payload.get("trades_sampling") is not None or not payload.get("trades"):
            continue
        result = _strip_strategy_trades(path)
        if result is None:
            continue
        before, after = result
        freed += max(0, before - after)
        _mark_detail_pruned(store, job_id)
        pruned += 1
    return {"pruned": pruned, "freed_bytes": freed}


def prune_assessment_details(store, *, keep: int = ASSESSMENT_KEEP_RESULTS) -> dict[str, Any]:
    """每个对象仅保留最近 keep 份完整初检明细；更早的删除明细、保留统计结果。"""
    keep = max(1, int(keep))
    with store.connection() as db:
        signal_rows = db.execute(
            """SELECT id, config, metrics FROM jobs
               WHERE kind='signal_assessment' AND state='succeeded'
               ORDER BY coalesce(finished_at, created_at) DESC, rowid DESC"""
        ).fetchall()
        strategy_rows = db.execute(
            """SELECT id, config, metrics FROM jobs
               WHERE kind='strategy' AND state='succeeded' AND request_key LIKE ?
               ORDER BY coalesce(finished_at, created_at) DESC, rowid DESC""",
            (STRATEGY_ASSESSMENT_KEY_PREFIX + "%",),
        ).fetchall()

    pruned_signal = 0
    pruned_strategy = 0
    freed = 0
    seen_signal: dict[str, int] = {}
    for job_id, config_raw, metrics_raw in signal_rows:
        config = _loads(config_raw)
        object_key = str(config.get("signal_id") or (config.get("signal") or {}).get("id") or job_id)
        rank = seen_signal.get(object_key, 0)
        seen_signal[object_key] = rank + 1
        if rank < keep:
            continue
        metrics = _loads(metrics_raw)
        if metrics.get("detail_pruned"):
            continue
        path = store.signal_detail_path(job_id)
        existed = path.exists()
        if existed:
            freed += path.stat().st_size
            path.unlink(missing_ok=True)
        if existed or metrics.get("trigger_detail_rows") is not None:
            _mark_detail_pruned(store, job_id)
            pruned_signal += 1

    seen_strategy: dict[str, int] = {}
    for job_id, config_raw, metrics_raw in strategy_rows:
        config = _loads(config_raw)
        object_key = str(config.get("strategy_id") or job_id)
        rank = seen_strategy.get(object_key, 0)
        seen_strategy[object_key] = rank + 1
        if rank < keep:
            continue
        metrics = _loads(metrics_raw)
        if metrics.get("detail_pruned"):
            continue
        result = _strip_strategy_trades(store.result_path(job_id))
        if result is None:
            continue
        before, after = result
        freed += max(0, before - after)
        _mark_detail_pruned(store, job_id)
        pruned_strategy += 1

    if pruned_signal or pruned_strategy:
        logger.info(
            "初检明细清理: signal=%d strategy=%d freed=%.2fMB",
            pruned_signal, pruned_strategy, freed / 1048576,
        )
    return {
        "signal_pruned": pruned_signal,
        "strategy_pruned": pruned_strategy,
        "freed_bytes": freed,
    }


def _file_size(path: Path) -> int:
    try:
        return path.stat().st_size if path.exists() else 0
    except OSError:
        return 0


_SIGNAL_ROWS_SQL = """SELECT id, metrics FROM jobs
    WHERE kind='signal_assessment' AND state='succeeded'"""
_STRATEGY_ROWS_SQL = """SELECT id, metrics FROM jobs
    WHERE kind='strategy' AND state='succeeded' AND request_key LIKE ?"""


def _summarize_assessment_rows(
    signal_rows: list[tuple[str, Any]],
    strategy_rows: list[tuple[str, Any]],
    results_dir: Path,
) -> dict[str, Any]:
    """按结果目录汇总初检占用：信号分统计摘要与触发明细，策略为结果文件。"""
    signal_stats_bytes = 0
    signal_detail_bytes = 0
    signal_detail_files = 0
    signal_pruned = 0
    for job_id, metrics_raw in signal_rows:
        signal_stats_bytes += _file_size(results_dir / f"{job_id}.json.gz")
        detail = results_dir / f"{job_id}.signal-events.parquet"
        size = _file_size(detail)
        if size:
            signal_detail_bytes += size
            signal_detail_files += 1
        if _loads(metrics_raw).get("detail_pruned"):
            signal_pruned += 1

    strategy_result_bytes = 0
    strategy_pruned = 0
    for job_id, metrics_raw in strategy_rows:
        strategy_result_bytes += _file_size(results_dir / f"{job_id}.json.gz")
        if _loads(metrics_raw).get("detail_pruned"):
            strategy_pruned += 1

    total = signal_stats_bytes + signal_detail_bytes + strategy_result_bytes
    return {
        "signal": {
            "results": len(signal_rows),
            "statistics_bytes": signal_stats_bytes,
            "detail_bytes": signal_detail_bytes,
            "detail_files": signal_detail_files,
            "detail_pruned": signal_pruned,
            "total_bytes": signal_stats_bytes + signal_detail_bytes,
        },
        "strategy": {
            "results": len(strategy_rows),
            "result_bytes": strategy_result_bytes,
            "detail_pruned": strategy_pruned,
            "total_bytes": strategy_result_bytes,
        },
        "total_bytes": total,
        "keep_results": ASSESSMENT_KEEP_RESULTS,
    }


def assessment_storage_stats(store) -> dict[str, Any]:
    """统计初检结果占用：信号分统计/明细，策略为结果文件（统计+抽样明细）。"""
    with store.connection() as db:
        signal_rows = db.execute(_SIGNAL_ROWS_SQL).fetchall()
        strategy_rows = db.execute(
            _STRATEGY_ROWS_SQL, (STRATEGY_ASSESSMENT_KEY_PREFIX + "%",)
        ).fetchall()
    return _summarize_assessment_rows(signal_rows, strategy_rows, store.results_dir)


def assessment_storage_stats_for_dir(data_dir: Path | str) -> dict[str, Any]:
    """只读统计 ``<data_dir>/backtest_jobs`` 初检结果占用；库不存在/不可读时返回零值。

    供数据页存储统计使用：不构造 BacktestJobStore（避免建表等写副作用），
    以 SQLite 只读模式打开，查询失败时按 0 处理以免拖垮 /api/data/status。
    """
    root = Path(data_dir) / "backtest_jobs"
    db_path = root / "jobs.sqlite3"
    results_dir = root / "results"
    if not db_path.exists():
        return _summarize_assessment_rows([], [], results_dir)
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error:
        logger.debug("初检存储统计跳过：无法只读打开 %s", db_path, exc_info=True)
        return _summarize_assessment_rows([], [], results_dir)
    try:
        signal_rows = conn.execute(_SIGNAL_ROWS_SQL).fetchall()
        strategy_rows = conn.execute(
            _STRATEGY_ROWS_SQL, (STRATEGY_ASSESSMENT_KEY_PREFIX + "%",)
        ).fetchall()
    except sqlite3.Error:
        logger.debug("初检存储统计跳过：查询失败", exc_info=True)
        return _summarize_assessment_rows([], [], results_dir)
    finally:
        conn.close()
    return _summarize_assessment_rows(signal_rows, strategy_rows, results_dir)
