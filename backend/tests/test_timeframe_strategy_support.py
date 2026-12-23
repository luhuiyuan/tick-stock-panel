"""周线/月线周期聚合与策略运行支持测试。"""
from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
from types import SimpleNamespace

import polars as pl

from app.services.screener import ScreenerService
from app.services.timeframe_data import (
    daily_bars_to_periods,
    normalize_timeframe,
    required_daily_bars,
    resample_daily_bars,
)
from app.strategy.engine import StrategyEngine


def _daily_rows(n: int = 80):
    start = date(2024, 1, 1)
    rows = []
    for i in range(n):
        d = start + timedelta(days=i)
        if d.weekday() >= 5:
            continue
        close = 10.0 + i * 0.1
        rows.append({
            "symbol": "600000.SH", "date": d,
            "open": close - 0.1, "high": close + 0.3, "low": close - 0.4,
            "close": close, "volume": 1000.0 + i, "amount": 5e8,
            "raw_close": close, "raw_high": close + 0.3, "raw_low": close - 0.4,
            "turnover_rate": 0.01,
            "consecutive_limit_ups": 0, "consecutive_limit_downs": 0,
        })
    return pl.DataFrame(rows)


def test_resample_week_and_month_ohlcv():
    daily = _daily_rows(25)
    weekly = resample_daily_bars(daily, "1w")
    assert weekly.height == daily.select(pl.col("date").dt.truncate("1w").n_unique()).item()
    first = weekly.row(0, named=True)
    week_rows = daily.filter(pl.col("date").dt.truncate("1w") == pl.col("date").dt.truncate("1w").min())
    assert first["open"] == week_rows["open"].first()
    assert first["high"] == week_rows["high"].max()
    assert first["low"] == week_rows["low"].min()
    assert first["close"] == week_rows["close"].last()
    assert first["volume"] == week_rows["volume"].sum()
    assert first["date"] == week_rows["date"].max()

    monthly = resample_daily_bars(daily, "1M")
    jan = monthly.filter(pl.col("date").dt.month() == 1).row(0, named=True)
    jan_rows = daily.filter(pl.col("date").dt.month() == 1)
    assert jan["close"] == jan_rows["close"].last()
    assert jan["volume"] == jan_rows["volume"].sum()


def test_timeframe_aliases_and_warmup_scaling():
    assert normalize_timeframe("weekly") == "1w"
    assert normalize_timeframe("monthly") == "1M"
    assert required_daily_bars("1w", 10) == 55
    assert required_daily_bars("1M", 10) == 253
    assert daily_bars_to_periods("1w", 55) == 11


class _FakeRepo:
    def __init__(self, root: Path):
        self.store = SimpleNamespace(data_dir=root)
        self._instruments = pl.DataFrame({
            "symbol": ["600000.SH"], "name": ["测试股"],
            "total_shares": [1e9], "float_shares": [1e9],
        })

    def get_instruments_asset(self, asset_type):
        return self._instruments

    def get_matrix_data_generation(self, asset_type):
        return "test-generation"


class _FakeEngine:
    def has(self, sid):
        return False


def test_build_weekly_and_monthly_context_recomputes_indicators(tmp_path, monkeypatch):
    daily = _daily_rows(120)
    as_of = daily["date"].max()
    svc = ScreenerService(_FakeRepo(tmp_path), asset_type="stock")
    monkeypatch.setattr(svc, "_assert_integrity", lambda *a, **k: None)
    engine = _FakeEngine()
    engine.required_history_bars = lambda *a, **k: 10
    monkeypatch.setattr(svc, "_load_enriched_history", lambda d, n, **kw: daily.filter(pl.col("date") <= d))

    ctx = svc.build_strategy_context(engine, as_of, [], timeframe="1w")
    assert ctx.timeframe == "1w"
    assert ctx.current.height == 1 and ctx.current["date"][0] == as_of
    assert "ma5" in ctx.history.columns and "ma20" in ctx.history.columns
    assert ctx.history.height < daily.height
    assert ctx.current["close"][0] == daily.filter(pl.col("date") == as_of)["close"][0]

    mctx = svc.build_strategy_context(engine, as_of, [], timeframe="1M")
    assert mctx.timeframe == "1M"
    assert mctx.current.height == 1 and mctx.current["date"][0] == as_of


def test_weekly_strategy_runs_on_resampled_context(tmp_path, monkeypatch):
    daily = _daily_rows(120)
    as_of = daily["date"].max()
    svc = ScreenerService(_FakeRepo(tmp_path), asset_type="stock")
    monkeypatch.setattr(svc, "_assert_integrity", lambda *a, **k: None)
    engine = _FakeEngine()
    engine.required_history_bars = lambda *a, **k: 20
    monkeypatch.setattr(svc, "_load_enriched_history", lambda d, n, **kw: daily.filter(pl.col("date") <= d))
    ctx = svc.build_strategy_context(engine, as_of, [], timeframe="1w")

    strategy_dir = tmp_path / "strategies"
    strategy_dir.mkdir()
    (strategy_dir / "weekly_demo.py").write_text(
        "import polars as pl\n"
        "META = {'id':'weekly_demo','name':'周线演示','description':'demo','tags':[],"
        "'asset_types':['stock'],'timeframes':['1w'],'params':[],'scoring':{},"
        "'order_by':'score','descending':True,'limit':100}\n"
        "EXECUTION_BACKEND='polars_expr'\n"
        "ENTRY_SIGNALS=[]\nEXIT_SIGNALS=[]\n"
        "BASIC_FILTER={'enabled':False}\n"
        "def filter(df, params):\n"
        "    return pl.col('close') > pl.col('ma5')\n",
        encoding="utf-8",
    )
    real_engine = StrategyEngine(strategy_dirs=[strategy_dir])
    result = real_engine.run("weekly_demo", ctx)
    assert result.total == 1
    assert result.rows[0]["symbol"] == "600000.SH"


def test_weekly_frame_can_inject_only_needed_custom_signal(monkeypatch):
    from app.indicators import pipeline
    from app.indicators.pipeline import compute_indicators, compute_signals

    weekly = compute_indicators(resample_daily_bars(_daily_rows(120), "1w"))
    exprs = {
        "csg_weekly_demo": pl.col("close") > pl.col("ma5"),
        "csg_other": pl.col("close") < pl.col("ma5"),
    }
    monkeypatch.setattr(pipeline, "_custom_signal_exprs", exprs)
    out = compute_signals(weekly, needed={"csg_weekly_demo"})
    assert "csg_weekly_demo" in out.columns
    assert "csg_other" not in out.columns
    assert out["csg_weekly_demo"].dtype == pl.Boolean
