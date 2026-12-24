"""回归: ResolvedFeaturePlan 必须带 required_features 字段。

背景: engine._prepare_panel_features 在 polars_expr 路径用
feature_plan.required_features 判断是否附加多周期 (uf_mtf_*) 特征;
该字段一度只存在于中间对象 FeaturePlan, 导致所有非 matrix_native
回测在加载面板阶段直接 AttributeError。
"""
from __future__ import annotations

from datetime import date, timedelta

import polars as pl
import pytest

from app.backtest.engine import BacktestEngine
from app.backtest.strategy import ResolvedFeaturePlan, _merge_resolved_feature_plans


def _panel() -> pl.DataFrame:
    base = date(2024, 1, 2)
    rows = []
    for i in range(5):
        close = 10.0 + i * 0.1
        rows.append({
            "symbol": "A", "date": base + timedelta(days=i),
            "open": close - 0.05, "high": close + 0.1, "low": close - 0.1,
            "close": close, "volume": 1000.0,
        })
    return pl.DataFrame(rows)


def _plan(required_features: frozenset[str]) -> ResolvedFeaturePlan:
    return ResolvedFeaturePlan(
        base_columns=frozenset({"symbol", "date", "open", "high", "low", "close", "volume"}),
        intermediate_columns=frozenset(),
        indicator_columns=frozenset(),
        signal_columns=frozenset(),
        matrix_columns=frozenset(),
        instrument_columns=frozenset(),
        warmup_bars=60,
        execution_backend="polars_expr",
        required_features=required_features,
    )


def test_resolved_feature_plan_exposes_required_features() -> None:
    plan = _plan(frozenset({"close", "csg_demo_signal"}))
    assert plan.required_features == frozenset({"close", "csg_demo_signal"})
    # 默认值兼容旧构造点
    legacy = ResolvedFeaturePlan(
        base_columns=frozenset({"close"}),
        intermediate_columns=frozenset(),
        indicator_columns=frozenset(),
        signal_columns=frozenset(),
        matrix_columns=frozenset(),
        instrument_columns=frozenset(),
        warmup_bars=60,
    )
    assert legacy.required_features == frozenset()


def test_merge_resolved_feature_plans_unions_required_features() -> None:
    a = _plan(frozenset({"close", "uf_mtf_weekly_trend_up"}))
    b = _plan(frozenset({"close", "csg_demo_signal"}))
    merged = _merge_resolved_feature_plans([a, b])
    assert merged.required_features == frozenset({"close", "uf_mtf_weekly_trend_up", "csg_demo_signal"})


def test_prepare_panel_features_accepts_polars_expr_plan(monkeypatch) -> None:
    """非 matrix_native 计划 (如 P326) 不再因缺字段崩溃。"""
    from app.services import timeframe_data

    calls: list[int] = []

    def _attach(df, *args, **kwargs):
        calls.append(1)
        return df

    monkeypatch.setattr(timeframe_data, "attach_higher_timeframe_features", _attach)

    out = BacktestEngine._prepare_panel_features(
        _panel(),
        _plan(frozenset({"close", "csg_demo_signal"})),
        instruments=pl.DataFrame(),
        historical_shares=None,
        financials=None,
        attach_extensions=False,
    )
    assert out.height == 5
    assert calls == []  # 无 uf_mtf_ 因子不触发多周期附加


def test_prepare_panel_features_attaches_mtf_when_required(monkeypatch) -> None:
    from app.services import timeframe_data

    calls: list[int] = []

    def _attach(df, *args, **kwargs):
        calls.append(1)
        return df

    monkeypatch.setattr(timeframe_data, "attach_higher_timeframe_features", _attach)

    out = BacktestEngine._prepare_panel_features(
        _panel(),
        _plan(frozenset({"close", "uf_mtf_weekly_trend_up"})),
        instruments=pl.DataFrame(),
        historical_shares=None,
        financials=None,
        attach_extensions=False,
    )
    assert out.height == 5
    assert len(calls) == 1
