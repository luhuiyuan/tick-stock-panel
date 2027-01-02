"""storage 统计求和不变量测试 — total_size_mb 必须等于各部分之和, 不得重复累加。

历史 bug: other_dirs 循环被复制了两遍, 且 financials 既在 other_dirs 里又有专属
统计块 —— financials 被计入 3 次、pools/backtest_results/screener_results/ai_cache
各计入 2 次, total_size_mb 虚高。此测试用精确整 MB 文件锁定总和不变量。
"""
from __future__ import annotations

from pathlib import Path

from app.api.data import _compute_storage

MB = 1024 * 1024


def _write_mb(path: Path, mb: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"\0" * int(mb * MB))


def _build_tree(data_dir: Path) -> None:
    _write_mb(data_dir / "kline_daily" / "part.parquet", 1.0)
    _write_mb(data_dir / "financials" / "metrics" / "part.parquet", 2.0)
    _write_mb(data_dir / "pools" / "p.json", 1.0)
    _write_mb(data_dir / "backtest_results" / "r.json", 1.0)
    _write_mb(data_dir / "screener_results" / "s.json", 1.0)
    _write_mb(data_dir / "ai_cache" / "c.json", 1.0)
    _write_mb(data_dir / "capabilities.json", 0.5)  # 根目录散文件


def test_total_equals_sum_of_parts(tmp_path):
    _build_tree(tmp_path)
    stats = _compute_storage(tmp_path)

    parts_mb = (
        stats["daily_size_mb"]            # 1.0  (subdirs 表)
        + stats["financials_size_mb"]     # 2.0  (专属统计块)
        + 1.0 + 1.0 + 1.0 + 1.0           # pools/backtest/screener/ai_cache (单次循环)
        + 0.5                             # 根目录散文件
    )
    assert stats["total_size_mb"] == parts_mb == 7.5


def test_financials_counted_once_not_three_times(tmp_path):
    _build_tree(tmp_path)
    stats = _compute_storage(tmp_path)

    assert stats["financials_files"] == 1
    assert stats["financials_size_mb"] == 2.0
    # 旧 bug: financials 计 3 次 (6MB) + 其余 4 目录各计 2 次 (8MB) → 15.5
    assert stats["total_size_mb"] != 15.5


def test_missing_dirs_contribute_zero(tmp_path):
    _write_mb(tmp_path / "kline_daily" / "part.parquet", 1.0)
    stats = _compute_storage(tmp_path)

    # financials 目录不存在时不含其明细键 (既有行为), 且不贡献任何体积
    assert stats.get("financials_files", 0) == 0
    assert stats.get("financials_size_mb", 0.0) == 0.0
    assert stats["total_size_mb"] == 1.0


def test_etf_minute_size_and_coverage_are_independent(tmp_path):
    from types import SimpleNamespace

    from app.api.data import _safe_aggregate_minute

    _write_mb(tmp_path / "kline_etf_minute/date=2026-12-17/part.parquet", 1)
    _write_mb(tmp_path / "kline_minute/date=2026-12-18/part.parquet", 2)
    stats = _compute_storage(tmp_path)
    assert stats["etf_minute_size_mb"] == 1
    assert stats["minute_size_mb"] == 2
    assert stats["total_size_mb"] == 3
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    assert _safe_aggregate_minute(repo, "etf")["earliest_date"] == "2026-12-17"
    assert _safe_aggregate_minute(repo, "etf")["earliest_date"] == "2026-12-18"


def test_assessment_storage_added_to_storage_and_total(tmp_path):
    """初检结果（信号统计/明细 + 策略结果文件）计入存储卡片统计与总占用。"""
    import json
    import sqlite3

    _write_mb(tmp_path / "kline_daily" / "part.parquet", 1.0)
    root = tmp_path / "backtest_jobs"
    results = root / "results"
    results.mkdir(parents=True)
    db = sqlite3.connect(root / "jobs.sqlite3")
    db.execute(
        "CREATE TABLE jobs (id TEXT PRIMARY KEY, kind TEXT, state TEXT, "
        "request_key TEXT, metrics TEXT)"
    )
    db.execute(
        "INSERT INTO jobs VALUES (?,?,?,?,?)",
        ("s1", "signal_assessment", "succeeded", "confirmed-research:signal:x",
         json.dumps({"detail_pruned": True})),
    )
    db.execute(
        "INSERT INTO jobs VALUES (?,?,?,?,?)",
        ("st1", "strategy", "succeeded", "performance-strategy-assessment:y",
         json.dumps({})),
    )
    # 非初检任务不计入
    db.execute(
        "INSERT INTO jobs VALUES (?,?,?,?,?)",
        ("b1", "strategy", "succeeded", "ordinary-backtest:z", "{}"),
    )
    db.commit()
    db.close()
    _write_mb(results / "s1.json.gz", 0.25)
    _write_mb(results / "s1.signal-events.parquet", 2.0)
    _write_mb(results / "st1.json.gz", 0.5)
    _write_mb(results / "b1.json.gz", 9.0)

    stats = _compute_storage(tmp_path)

    assessment = stats["assessment"]
    assert assessment["signal"]["results"] == 1
    assert assessment["signal"]["detail_files"] == 1
    assert assessment["signal"]["detail_pruned"] == 1
    assert assessment["signal"]["statistics_bytes"] == int(0.25 * MB)
    assert assessment["signal"]["detail_bytes"] == int(2.0 * MB)
    assert assessment["strategy"]["results"] == 1
    assert assessment["strategy"]["result_bytes"] == int(0.5 * MB)
    assert assessment["total_bytes"] == int(2.75 * MB)
    assert stats["assessment_files"] == 3  # 信号摘要 + 信号明细 + 策略结果
    assert stats["assessment_size_mb"] == 2.75
    # 普通回测结果不计入初检统计，也不计入总占用
    assert stats["total_size_mb"] == 1.0 + 2.75


def test_assessment_storage_missing_db_is_zero(tmp_path):
    stats = _compute_storage(tmp_path)
    assert stats["assessment_files"] == 0
    assert stats["assessment_size_mb"] == 0.0
    assert stats["total_size_mb"] == 0
