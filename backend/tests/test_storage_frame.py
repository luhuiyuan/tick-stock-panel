"""落盘窄帧 (compute_storage_frame) 与全量 enriched 的存储列一致性。"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from app.indicators import pipeline
from app.strategy import custom_signals


@pytest.fixture(autouse=True)
def _limit_signal_definitions(monkeypatch):
    """注入涨跌停信号定义, 避免依赖运行目录的用户信号数据。"""

    def _cond(left, op, right):
        return {"left": left, "op": op, "right": right, "leftDays": 0, "rightDays": 0}

    sigs = [
        {"id": "limit_up", "column": "signal_limit_up",
         "conditions": [_cond("raw_close", ">", "0"),
                        _cond("raw_close", ">=", "field:limit_up_price")]},
        {"id": "limit_down", "column": "signal_limit_down",
         "conditions": [_cond("raw_close", ">", "0"),
                        _cond("raw_close", "<=", "field:limit_down_price")]},
    ]
    monkeypatch.setattr(
        pipeline, "_custom_signal_exprs", custom_signals.build_expressions(
            [{**s, "name": s["id"], "kind": "both", "enabled": True} for s in sigs]
        )
    )


def _raw_panel() -> pl.DataFrame:
    """两只股票 12 个交易日; 第二只最后一天一字涨停, 覆盖涨跌停/连板口径。"""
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
                close = round(close * 1.2, 2)  # 创业板涨停
            rows.append({
                "symbol": symbol,
                "date": day,
                "open": close,
                "high": close,
                "low": close,
                "close": close,
                "volume": 10000.0 + i * 100,
                "amount": (10000.0 + i * 100) * close,
                "quote_ts": 1_780_000_000_000 + i * 86_400_000,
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


def test_storage_frame_matches_enriched_storage_cols():
    raw = _raw_panel()
    instruments = _instruments()

    storage = pipeline.compute_storage_frame(raw, instruments=instruments)
    full = pipeline.compute_enriched(raw, instruments=instruments)
    expected = pipeline._select_storage_cols(full)

    assert storage.columns == expected.columns
    assert storage.equals(expected)
    # 存储列含换手率与连板数 (计算链确实跑过涨跌停/股本逻辑)
    assert "turnover_rate" in storage.columns
    assert "consecutive_limit_ups" in storage.columns
    assert "consecutive_limit_downs" in storage.columns
    assert storage["turnover_rate"].null_count() == 0


def test_storage_frame_skips_signal_and_factor_injection(monkeypatch):
    def _fail(*args, **kwargs):
        raise AssertionError("落盘路径不应注入自定义信号/物化因子")

    monkeypatch.setattr(custom_signals, "inject", _fail)
    monkeypatch.setattr(custom_signals, "materialize_factor_columns", _fail)
    monkeypatch.setattr(pipeline, "_get_custom_signal_exprs", _fail)

    frame = pipeline.compute_storage_frame(_raw_panel(), instruments=_instruments())

    assert frame.height == _raw_panel().height
    assert "signal_limit_up" not in frame.columns


def test_storage_frame_without_instruments_keeps_plain_columns():
    frame = pipeline.compute_storage_frame(_raw_panel())
    assert "turnover_rate" not in frame.columns
    assert "consecutive_limit_ups" not in frame.columns
    assert {"symbol", "date", "open", "close", "raw_close"}.issubset(frame.columns)


def test_frozen_limit_signals_accepts_all_limit_outputs():
    raw = pipeline._prepare_raw_frame(_raw_panel(), None)
    frame = pipeline.compute_indicators(raw, needed=set(pipeline._STORAGE_INDICATORS))

    out = pipeline.compute_limit_signals(
        frame,
        _instruments(),
        needed=set(pipeline._STORAGE_LIMIT_OUTPUTS),
        include_custom_signals=False,
    )

    for col in ("limit_up_price", "limit_down_price", "consecutive_limit_ups",
                "consecutive_limit_downs", "turnover_rate"):
        assert col in out.columns
    assert "signal_limit_up" not in out.columns


def test_compute_enriched_include_signals_false_skips_signals():
    raw = _raw_panel()
    instruments = _instruments()

    plain = pipeline.compute_enriched(raw, instruments=instruments, include_signals=False)
    full = pipeline.compute_enriched(raw, instruments=instruments)

    assert "signal_limit_up" not in plain.columns
    assert "signal_limit_up" in full.columns
    # 指标列仍完整 (展示路径需要)
    assert {"ma5", "macd_dif", "rsi_14", "change_pct"}.issubset(plain.columns)
    assert plain.width < full.width
