"""compute_enriched 按需注入信号 (needed) 的行为。"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from app.indicators import pipeline
from app.strategy import custom_signals


@pytest.fixture(autouse=True)
def _three_signals(monkeypatch):
    """三个信号: 一个依赖涨跌停判定价 (post 组), 两个普通信号。"""
    exprs = {
        "signal_limit_up": (
            (pl.col("raw_close") > 0) & (pl.col("raw_close") >= pl.col("limit_up_price"))
        ),
        "signal_volume_surge": pl.col("vol_ratio_5d") > 2,
        "signal_other": pl.col("close") > pl.col("ma5"),
    }
    monkeypatch.setattr(pipeline, "_custom_signal_exprs", exprs)


def _raw_panel() -> pl.DataFrame:
    days = []
    d = date(2026, 6, 1)
    while len(days) < 12:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    rows = []
    for i, day in enumerate(days):
        for symbol, base in (("600001.SH", 10.0), ("300001.SZ", 20.0)):
            close = base + 0.1 * i
            if symbol == "300001.SZ" and i == len(days) - 1:
                close = round(close * 1.2, 2)
            rows.append({
                "symbol": symbol,
                "date": day,
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": 10000.0 + i * 100,
                "amount": (10000.0 + i * 100) * close,
            })
    return pl.DataFrame(rows)


def _instruments() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600001.SH", "300001.SZ"],
        "name": ["普通股A", "普通股B"],
        "limit_up": [0.0, 0.0],
        "limit_down": [0.0, 0.0],
        "float_shares": [100_000_000.0, 200_000_000.0],
        "listing_date": [date(2010, 1, 1), date(2015, 1, 1)],
        "as_of": [date(2026, 6, 30), date(2026, 6, 30)],
    })


def test_needed_only_injects_requested_signals():
    raw = _raw_panel()
    instruments = _instruments()

    full = pipeline.compute_enriched(raw, instruments=instruments)
    part = pipeline.compute_enriched(
        raw, instruments=instruments, needed={"signal_volume_surge"},
    )

    assert "signal_volume_surge" in part.columns
    assert "signal_limit_up" not in part.columns
    assert "signal_other" not in part.columns
    assert part.width < full.width
    # 指标列仍然完整
    assert {"ma5", "macd_dif", "rsi_14"}.issubset(part.columns)


def test_needed_limit_signal_pulls_limit_price_columns():
    part = pipeline.compute_enriched(
        _raw_panel(), instruments=_instruments(), needed={"signal_limit_up"},
    )

    assert "signal_limit_up" in part.columns
    assert "limit_up_price" in part.columns
    assert "signal_volume_surge" not in part.columns


def test_needed_storage_outputs_keeps_turnover_and_streaks():
    part = pipeline.compute_enriched(
        _raw_panel(),
        instruments=_instruments(),
        needed=set(pipeline._STORAGE_LIMIT_OUTPUTS),
    )

    for col in ("limit_up_price", "limit_down_price", "consecutive_limit_ups",
                "consecutive_limit_downs", "turnover_rate"):
        assert col in part.columns
    assert not any(c.startswith("signal_") for c in part.columns)


def test_needed_empty_skips_all_signals(monkeypatch):
    calls = {"materialize": 0}
    original = custom_signals.materialize_factor_columns

    def _count(*args, **kwargs):
        calls["materialize"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(custom_signals, "materialize_factor_columns", _count)
    part = pipeline.compute_enriched(
        _raw_panel(), instruments=_instruments(), needed=set(),
    )

    assert not any(c.startswith("signal_") for c in part.columns)
    assert calls["materialize"] >= 1  # 仍会走一次空集合过滤, 但不物化因子


def test_screener_sql_condition_extracts_signal_columns():
    from app.services.screener import _SIGNAL_COLUMN_RE

    sql = "signal_limit_up = true AND csg_foo = true AND close > ma20"
    assert set(_SIGNAL_COLUMN_RE.findall(sql)) == {"signal_limit_up", "csg_foo"}
