"""P0 止血: 重算窗口/批大小、整日异常分片、qatdx 熔断、失败刷新退避。"""
from __future__ import annotations

import time as time_mod
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest

from app.indicators import pipeline
from app.market_time import CN_TZ
from app.services import daily_health, data_integrity, repair_daily
from app.tickflow.repository import DataStore, KlineRepository


def _raw_frame(day: date, symbols: list[str], close: float = 10.0) -> pl.DataFrame:
    n = len(symbols)
    return pl.DataFrame({
        "symbol": symbols, "date": [day] * n,
        "open": [close] * n, "high": [close + 0.5] * n,
        "low": [close - 0.5] * n, "close": [close] * n,
        "volume": [1000.0] * n, "amount": [10000.0] * n,
    })


def _write_partition(root: Path, table: str, day: date, frame: pl.DataFrame) -> None:
    part = root / table / f"date={day}"
    part.mkdir(parents=True, exist_ok=True)
    frame.write_parquet(part / "part.parquet")


# ── 重算窗口与批大小 ────────────────────────────────────────────────


def test_recompute_batch_size_formula():
    assert pipeline._recompute_batch_size(250, 1000) == 200
    assert pipeline._recompute_batch_size(4600, 1000) == 10
    assert pipeline._recompute_batch_size(1, 1000) == 200
    assert pipeline._recompute_batch_size(250, 5) == 5   # 不放大用户更小配置


def test_warmup_start_uses_250_trading_days(monkeypatch):
    from app.services import trading_day

    start = date(2026, 10, 30)
    cal = {start - timedelta(days=i) for i in range(0, 400)}
    monkeypatch.setattr(trading_day, "cached_trading_calendar", lambda: cal)
    got = pipeline._recompute_warmup_start(start)
    earlier = sorted(d for d in cal if d < start)
    assert got == earlier[-250]


def test_warmup_start_falls_back_when_calendar_missing(monkeypatch):
    from app.services import trading_day

    start = date(2026, 10, 30)
    monkeypatch.setattr(trading_day, "cached_trading_calendar", lambda: None)
    got = pipeline._recompute_warmup_start(start)
    assert got < start - timedelta(days=300)


def test_recompute_reads_only_window_partitions(tmp_path, monkeypatch):
    from app.services import preferences

    repo = KlineRepository(DataStore(tmp_path))
    days = [date(2026, 1, 5) + timedelta(days=i) for i in range(5)]
    sym = "600001.SH"
    for day in days:
        _write_partition(tmp_path, "kline_daily", day, _raw_frame(day, [sym]))
        _write_partition(tmp_path, "kline_daily_enriched", day, _raw_frame(day, [sym]))
    # 只保留后 3 个分区作为窗口 (前 2 个模拟窗口外历史)
    window_start = days[2]
    monkeypatch.setattr(pipeline, "_recompute_warmup_start", lambda _start: window_start)
    monkeypatch.setattr(preferences, "get_enriched_batch_size", lambda: 1000)

    seen_sources: list[list[Path]] = []
    original = pipeline.scan_daily_parquet

    def spy(source, **kwargs):
        seen_sources.append([Path(p) for p in source])
        return original(source, **kwargs)

    monkeypatch.setattr(pipeline, "scan_daily_parquet", spy)
    pipeline.recompute_daily_symbols(repo, "stock", start=days[-1], symbols=[sym])

    assert len(seen_sources) == 1
    assert len(seen_sources[0]) == 3
    assert all(
        p.parent.name in {f"date={d}" for d in days[2:]}
        for p in seen_sources[0]
    )


# ── 整日异常按日期分片重算 ───────────────────────────────────────────


def test_full_day_issue_recomputes_one_day_per_slice(tmp_path, monkeypatch):
    from app.services import kline_sync, preferences

    monkeypatch.setattr(preferences, "load", lambda: {})
    repo = KlineRepository(DataStore(tmp_path))
    sym = "600001.SH"
    d1, d2 = date(2026, 10, 27), date(2026, 10, 29)
    for day in (d1, d2):
        _write_partition(tmp_path, "kline_daily", day, _raw_frame(day, [sym]))
        _write_partition(tmp_path, "kline_daily_enriched", day, _raw_frame(day, [sym]))
    issues = [
        data_integrity.IntegrityIssue(d1, "kline_daily", "corrupt", symbols=(), reason="文件损坏"),
        data_integrity.IntegrityIssue(d2, "kline_daily", "corrupt", symbols=(), reason="文件损坏"),
    ]
    daily_health.record_scan(tmp_path, issues, assets=["stock"], start=d1, end=d2)

    def fetch(symbols, _caps, *, start_time, end_time, asset_type="stock", on_chunk_done=None):
        day = start_time.date()
        yield _raw_frame(day, [sym])

    monkeypatch.setattr(kline_sync, "iter_daily_frames", fetch)
    monkeypatch.setattr(repair_daily, "_refresh_repair_dependents", lambda *a, **k: None)

    calls: list[tuple] = []

    def fake_recompute(_repo, asset, **kw):
        calls.append((asset, kw["start"], kw.get("end"), kw["symbols"]))
        return 1

    monkeypatch.setattr(pipeline, "recompute_daily_symbols", fake_recompute)

    repair_daily.repair_integrity_issues(
        repo, SimpleNamespace(has=lambda _: True), issues,
        backup_dir=tmp_path / "integrity_backups" / "slice",
    )

    assert calls == [
        ("stock", d1, d1, None),
        ("stock", d2, d2, None),
    ]
    assert daily_health.snapshot(tmp_path)["entries"] == []


# ── qatdx 连续失败熔断 ───────────────────────────────────────────────


def test_qatdx_aborts_after_consecutive_failures(monkeypatch):
    from app.plugins.qatdx.provider import (
        _DAILY_MAX_CONSECUTIVE_FAILURES,
        QatdxDailyAbortError,
        QatdxProvider,
    )

    provider = QatdxProvider()

    def boom(symbol, start_time, end_time, asset_type):
        raise TimeoutError("main host timeout")

    monkeypatch.setattr(provider, "_daily_one", boom)
    symbols = [f"6000{i:02d}.SH" for i in range(_DAILY_MAX_CONSECUTIVE_FAILURES + 3)]
    with pytest.raises(QatdxDailyAbortError, match="连续 20"):
        list(provider.iter_daily(symbols, None, None))


def test_qatdx_success_resets_consecutive_failure_counter(monkeypatch):
    from app.plugins.qatdx.provider import (
        _DAILY_MAX_CONSECUTIVE_FAILURES,
        QatdxDailyAbortError,
        QatdxProvider,
    )

    provider = QatdxProvider()
    # 19 失败 + 1 成功 → 计数清零, 之后连续 20 次失败才中止
    plan = ["fail"] * 19 + ["ok"] + ["fail"] * _DAILY_MAX_CONSECUTIVE_FAILURES
    index = {"n": 0}

    def flaky(symbol, start_time, end_time, asset_type):
        outcome = plan[index["n"]]
        index["n"] += 1
        if outcome == "ok":
            return _raw_frame(date(2026, 10, 27), [symbol])
        raise TimeoutError("transient")

    monkeypatch.setattr(provider, "_daily_one", flaky)
    symbols = [f"6000{i:02d}.SH" for i in range(len(plan))]
    with pytest.raises(QatdxDailyAbortError):
        list(provider.iter_daily(symbols, None, None))
    assert index["n"] == len(plan)


# ── 失败后立刻刷新自动修复退避 ───────────────────────────────────────


def test_failed_auto_repair_refreshes_backoff(tmp_path, monkeypatch):
    from app.services import integrity_check, pipeline_jobs

    # job_store 是进程级单例, 默认写真实 data/job_store; 隔离到 tmp_path, 避免测试污染
    monkeypatch.setattr(
        pipeline_jobs, "job_store",
        pipeline_jobs.JobStore(store_dir=tmp_path / "job_store"),
    )
    monkeypatch.setattr(
        integrity_check, "run_check",
        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("qatdx 熔断")),
    )
    recorded: list[date] = []
    monkeypatch.setattr(
        data_integrity, "_record_repair_attempt",
        lambda _data_dir, day: recorded.append(day),
    )
    state = SimpleNamespace(
        repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
        capabilities=SimpleNamespace(has=lambda _key: True),
        quote_service=None,
    )
    day = date(2026, 10, 27)
    job_id, is_new = data_integrity.launch_integrity_repair(state, day, "boot_integrity_check")
    assert is_new and job_id
    # launch 时记一次, 任务失败后立刻再记一次刷新时间戳
    deadline = time_mod.monotonic() + 5.0
    while time_mod.monotonic() < deadline and len(recorded) < 2:
        time_mod.sleep(0.02)
    assert len(recorded) == 2
    assert all(d == day for d in recorded)
    job = pipeline_jobs.job_store.get(job_id)
    assert job is not None and job["status"] == "failed"
    pipeline_jobs.release_run_slot(job_id)
