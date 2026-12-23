"""历史缓存重建的按需信号与修补后市场统计的小窗口重算。"""
from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl
import pytest

from app.indicators import pipeline
from app.parquet import ENRICHED_STORAGE_SCHEMA
from app.services import regime_builder
from app.strategy import custom_signals
from app.tickflow.repository import DataStore, KlineRepository


@pytest.fixture(autouse=True)
def _signals(monkeypatch):
    exprs = {
        "signal_limit_up": (
            (pl.col("raw_close") > 0) & (pl.col("raw_close") >= pl.col("limit_up_price"))
        ),
        "signal_volume_surge": pl.col("vol_ratio_5d") > 2,
        "signal_other": pl.col("close") > pl.col("ma5"),
    }
    monkeypatch.setattr(pipeline, "_custom_signal_exprs", exprs)


def _raw_panel(symbols: int = 2, days: int = 12) -> pl.DataFrame:
    trading = []
    d = date(2026, 6, 1)
    while len(trading) < days:
        if d.weekday() < 5:
            trading.append(d)
        d += timedelta(days=1)
    rows = []
    for i, day in enumerate(trading):
        for s in range(symbols):
            close = 10.0 + s + 0.1 * i
            symbol = f"60{s:04d}.SH"
            rows.append({
                "symbol": symbol, "date": day,
                "open": close, "high": close, "low": close, "close": close,
                "volume": 10000.0 + i * 100, "amount": (10000.0 + i * 100) * close,
                "raw_close": close, "raw_high": close, "raw_low": close,
            })
    return pl.DataFrame(rows)


def test_history_window_needed_only_injects_requested_signals(tmp_path):
    result = pipeline.compute_enriched_history_window(
        _raw_panel(), tmp_path, sym_batch=1, needed={"signal_volume_surge"},
    )

    assert "signal_volume_surge" in result.columns
    assert "signal_other" not in result.columns
    assert "signal_limit_up" not in result.columns
    assert {"ma5", "macd_dif", "rsi_14"}.issubset(result.columns)


def test_history_window_without_signals_skips_injection(tmp_path):
    result = pipeline.compute_enriched_history_window(
        _raw_panel(), tmp_path, sym_batch=1, include_signals=False,
    )

    assert not any(c.startswith(("signal_", "csg_")) for c in result.columns)
    assert "ma20" in result.columns


def test_history_window_batches_follow_preference(monkeypatch, tmp_path):
    monkeypatch.setattr("app.services.preferences.get_enriched_batch_size", lambda: 3)
    monkeypatch.setattr(pipeline, "_adaptive_sym_batch", lambda default, _rows: default)
    raw = _raw_panel(symbols=7, days=2)
    batches: list[int] = []
    original = pipeline.compute_indicators

    def spy(df, *args, **kwargs):
        batches.append(df["symbol"].n_unique())
        return original(df, *args, **kwargs)

    monkeypatch.setattr(pipeline, "compute_indicators", spy)
    pipeline.compute_enriched_history_window(raw, tmp_path)

    assert batches, "应当按 symbol 分批计算"
    assert max(batches) <= 3
    assert len(batches) >= 3


def _trading_days(n: int) -> list[date]:
    days: list[date] = []
    d = date(2026, 9, 1)
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _write_store(tmp_path) -> date:
    days = _trading_days(40)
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
            [pl.col(name).cast(dtype).alias(name) if name in ("symbol", "date", "open", "high", "low",
                                                              "close", "volume", "amount",
                                                              "raw_close", "raw_high", "raw_low")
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
    return days[-1]


def test_refresh_enriched_requests_display_and_storage_signals(tmp_path, monkeypatch):
    latest = _write_store(tmp_path)
    repo = KlineRepository(DataStore(tmp_path))
    repo.clear_cache()
    monkeypatch.setattr(repo, "_latest_enriched_date_duckdb", lambda: latest)
    monkeypatch.setattr(repo, "_build_live_agg", lambda *_a, **_k: None)
    monkeypatch.setattr("app.strategy_library.strategy_dirs", lambda _data_dir: [])

    captured: dict = {}
    original = pipeline.compute_enriched_history_window

    def spy(df, data_dir, **kwargs):
        captured.update(kwargs)
        return original(df, data_dir, **kwargs)

    monkeypatch.setattr(pipeline, "compute_enriched_history_window", spy)
    assert repo._refresh_enriched() is False

    needed = captured.get("needed")
    assert needed is not None
    assert set(custom_signals.DISPLAY_SIGNAL_COLUMNS) <= needed
    assert set(pipeline._STORAGE_LIMIT_OUTPUTS) <= needed
    history = repo._enriched_history_cache
    assert history is not None
    assert "signal_other" not in history.columns  # 非展示/非策略引用信号不注入
    assert "signal_volume_surge" in history.columns


def test_regime_batch_use_cache_false_skips_memory_cache(monkeypatch, tmp_path):
    calls: list[tuple] = []

    class _Repo:
        store = SimpleNamespace(data_dir=tmp_path)

        def get_enriched_range(self, *args, **kwargs):
            calls.append((args, kwargs))
            raise AssertionError("use_cache=False 不得读取内存缓存")

    monkeypatch.setattr(regime_builder, "_load_index_pct", lambda *_a, **_k: {})
    monkeypatch.setattr(regime_builder, "_scan_enriched_fallback", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "app.services.market_mainline.load_risk_warning_symbols", lambda *_a, **_k: set(),
    )

    result = regime_builder.run_regime_batch(
        _Repo(), date(2026, 12, 21), date(2026, 12, 21), use_cache=False,
    )

    assert result.is_empty()
    assert calls == []


def test_enriched_partition_files_trim_window(tmp_path):
    for ds in ("2026-11-01", "2026-11-20", "2026-12-01", "2026-12-21"):
        part = tmp_path / f"date={ds}" / "part.parquet"
        part.parent.mkdir(parents=True)
        part.write_bytes(b"")

    files = regime_builder._enriched_partition_files(tmp_path, date(2026, 11, 20), date(2026, 12, 1))

    assert [p.split("/")[-2] for p in files] == ["date=2026-11-20", "date=2026-12-01"]
