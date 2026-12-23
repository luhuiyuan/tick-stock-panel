"""历史缓存只取已收盘数据: 盘中今日分区写入不再拖垮全量重建。"""
from __future__ import annotations

from datetime import date, datetime, timedelta

import polars as pl
import pytest

from app.indicators import pipeline
from app.parquet import ENRICHED_STORAGE_SCHEMA
from app.repository import cache_mixin
from app.tickflow.repository import DataStore, KlineRepository


@pytest.fixture(autouse=True)
def _signals(monkeypatch):
    monkeypatch.setattr(pipeline, "_custom_signal_exprs", {})


def _trading_days(n: int, end: date) -> list[date]:
    days: list[date] = []
    d = end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return sorted(days)


def _write_store(tmp_path, end: date, n: int = 30) -> list[date]:
    days = _trading_days(n, end)
    for symbol in ("600000.SH", "000001.SZ"):
        close = [round(10 + i * 0.05, 2) for i in range(len(days))]
        bars = pl.DataFrame({
            "symbol": [symbol] * len(days),
            "date": days,
            "open": close, "high": close, "low": close, "close": close,
            "volume": [1000.0] * len(days),
            "amount": [c * 1000 for c in close],
            "raw_close": close, "raw_high": close, "raw_low": close,
        }).select(
            [pl.col(name).cast(dtype).alias(name)
             if name in ("symbol", "date", "open", "high", "low", "close",
                         "volume", "amount", "raw_close", "raw_high", "raw_low")
             else pl.lit(None).cast(dtype).alias(name)
             for name, dtype in ENRICHED_STORAGE_SCHEMA.items()]
        )
        for day in days:
            part = tmp_path / "kline_daily_enriched" / f"date={day.isoformat()}" / "part.parquet"
            part.parent.mkdir(parents=True, exist_ok=True)
            frame = bars.filter(pl.col("date") == day)
            if part.exists():
                frame = pl.concat([pl.read_parquet(part), frame])
            frame.write_parquet(part)
    return days


def test_closed_history_end_excludes_today_only_during_session(monkeypatch):
    repo = object.__new__(KlineRepository)
    today = date(2026, 12, 23)
    prev = date(2026, 12, 22)
    monkeypatch.setattr(cache_mixin, "cn_today", lambda: today)
    monkeypatch.setattr(repo, "_live_agg_baseline_date", lambda d: prev)

    monkeypatch.setattr(cache_mixin, "cn_now", lambda: datetime(2026, 12, 23, 10, 30))
    assert repo._closed_history_end(today) == prev

    monkeypatch.setattr(cache_mixin, "cn_now", lambda: datetime(2026, 12, 23, 15, 30))
    assert repo._closed_history_end(today) == today

    # 最新日早于今天 (盘前/周末/已收盘数据) 时直接就是已收盘区间
    monkeypatch.setattr(cache_mixin, "cn_now", lambda: datetime(2026, 12, 23, 10, 30))
    assert repo._closed_history_end(prev) == prev


def test_intraday_refresh_ignores_today_partition_churn(tmp_path, monkeypatch):
    """盘中重建期间今日分区换代, 已收盘历史仍应建成且不触发换代丢弃。"""
    today = date(2026, 12, 23)
    days = _write_store(tmp_path, today, n=80)
    prev = days[-2]
    repo = KlineRepository(DataStore(tmp_path))
    repo.clear_cache()
    monkeypatch.setattr(cache_mixin, "cn_today", lambda: today)
    monkeypatch.setattr(cache_mixin, "cn_now", lambda: datetime(2026, 12, 23, 10, 30))
    monkeypatch.setattr(repo, "_latest_enriched_date_duckdb", lambda: today)
    monkeypatch.setattr(repo, "_live_agg_baseline_date", lambda d: prev)
    monkeypatch.setattr("app.strategy_library.strategy_dirs", lambda _data_dir: [])

    original = pipeline.compute_enriched_history_window

    def churn_today(df, data_dir, **kwargs):
        result = original(df, data_dir, **kwargs)
        # 模拟盘中实时行情在计算期间覆写今日分区并更换世代
        repo.flush_live_enriched(df.filter(pl.col("date") == today))
        return result

    monkeypatch.setattr(pipeline, "compute_enriched_history_window", churn_today)

    assert repo._refresh_enriched() is False
    history = repo._enriched_history_cache
    assert history is not None
    assert history["date"].max() == prev
    assert repo._enriched_cache_date == today
    assert repo._enriched_cache is not None and not repo._enriched_cache.is_empty()
    assert repo._enriched_cache["date"].max() == today
    assert "ma5" in repo._enriched_cache.columns


def test_range_appends_live_tail_for_today(monkeypatch):
    repo = object.__new__(KlineRepository)
    prev = date(2026, 12, 22)
    before = date(2026, 12, 21)
    today = date(2026, 12, 23)
    cache = pl.DataFrame({
        "symbol": ["600000.SH", "600000.SH"],
        "date": [before, prev],
        "close": [10.0, 11.0],
        "change_pct": [0.0, 0.1],
        "csg_demo": [0, 1],
    })
    repo._enriched_history_cache = cache
    repo._enriched_history_start = before
    repo._enriched_history_snapshot = None
    repo._enriched_history_generation = None
    repo._enriched_cache = pl.DataFrame({
        "symbol": ["600000.SH"], "date": [today],
        "close": [12.0], "change_pct": [0.09],
    })
    repo._enriched_cache_date = today
    monkeypatch.setattr(
        "app.services.trading_day.prev_trading_day", lambda _d: prev,
    )

    result = repo.get_enriched_range(before, today, columns=["symbol", "date", "change_pct"])
    assert result is not None
    assert result["date"].to_list() == [before, prev, today]
    assert result["change_pct"].to_list() == pytest.approx([0.0, 0.1, 0.09])

    # 请求列在实时快照中缺失时不得拼出 null 列, 应返回 None 走慢路径
    assert repo.get_enriched_range(before, today, columns=["symbol", "date", "csg_demo"]) is None
    # 未指定列时也不允许缺列合并 (快照列集小于历史缓存列集)
    assert repo.get_enriched_range(before, today) is None


def test_history_span_uses_history_max_not_live_snapshot_date():
    repo = object.__new__(KlineRepository)
    repo._enriched_history_cache = pl.DataFrame({
        "symbol": ["600000.SH", "600000.SH"],
        "date": [date(2026, 12, 21), date(2026, 12, 22)],
    })
    repo._enriched_history_start = date(2026, 12, 21)
    repo._enriched_cache_date = date(2026, 12, 23)

    assert repo.get_enriched_history_span() == (date(2026, 12, 21), date(2026, 12, 22))


def _built_repo():
    """已建成缓存的最小仓库实例 (历史 + 今日快照 + live_agg 都在)。"""
    repo = KlineRepository.__new__(KlineRepository)
    import threading

    repo._warmup_lock = threading.Lock()
    repo._enriched_warming = False
    repo._warmup_thread = None
    repo._warmup_started_at = None
    repo._on_warmup_done = None
    repo._enriched_history_cache = pl.DataFrame({"symbol": ["600000.SH"], "date": [date(2026, 12, 22)]})
    repo._enriched_cache = pl.DataFrame({"symbol": ["600000.SH"], "date": [date(2026, 12, 23)]})
    repo._live_agg_cache = pl.DataFrame({"symbol": ["600000.SH"]})
    return repo


def _free_limiter(monkeypatch):
    import app.services.heavy_job_limiter as limiter_module

    monkeypatch.setattr(limiter_module, "shared_heavy_job_limiter", limiter_module.HeavyJobLimiter())
    monkeypatch.setattr(limiter_module, "_memory_admission_ok", lambda: True)


def test_start_enriched_warmup_skips_when_cache_already_built(monkeypatch):
    repo = _built_repo()
    started: list[int] = []
    monkeypatch.setattr(repo, "_warmup_enriched", lambda: started.append(1))

    repo.start_enriched_warmup()

    assert started == []
    assert repo._warmup_thread is None


def test_warmup_enriched_skips_rebuild_built_by_sync_path(monkeypatch):
    repo = _built_repo()
    rebuilds: list[int] = []
    monkeypatch.setattr(repo, "_refresh_enriched_impl", lambda: rebuilds.append(1))

    repo._warmup_enriched()

    assert rebuilds == []
    assert repo._enriched_warming is False


def test_refresh_enriched_skip_if_built_still_forces_manual_refresh(monkeypatch):
    _free_limiter(monkeypatch)
    repo = _built_repo()
    rebuilds: list[int] = []
    monkeypatch.setattr(repo, "_refresh_enriched_impl", lambda: rebuilds.append(1))

    # 懒加载/预热路径: 槽位到手时缓存已建成 -> 跳过
    assert repo._refresh_enriched(skip_if_built=True) is False
    assert rebuilds == []

    # 手动/管道刷新: 默认强制重建
    assert repo._refresh_enriched() is False
    assert rebuilds == [1]
