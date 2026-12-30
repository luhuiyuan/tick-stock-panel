"""post-limit 组信号（含复合信号）引用自定义因子时必须物化因子列。"""
from __future__ import annotations

import shutil
import types
from datetime import date, timedelta
from pathlib import Path

import polars as pl
import pytest

from app.backtest.engine import BacktestEngine
from app.backtest.strategy import StrategyDependencyResolver
from app.config import settings
from app.factors import store as factor_store
from app.factors.registry import isolated_registry
from app.indicators import pipeline
from app.strategy import custom_signals
from app.strategy.engine import StrategyEngine

SNAPSHOT = Path(__file__).resolve().parents[1] / "app" / "definition_snapshot"

P305_FACTORS = (
    "uf_p305_gap_count_5",
    "uf_p305_lu_count_20",
    "uf_p305_vol_ratio_20",
    "uf_p305_yang_count_4",
)
P305_TARGET = "csg_p305_four_signals_buy"
P305_EXIT = "csg_p118_exit_below_ma5"
P311_FACTORS = (
    "uf_p067_range_position_60",
    "uf_p187_lower_shadow_ratio",
    "uf_p187_signal_low",
    "uf_p311_low_vs_first_limit_open",
    "uf_p311_prior_limit_count5",
)
P311_TARGET = "csg_p311_limit_pullback_lian_yin_buy"
P311_EXIT = "csg_p311_break_signal_low_exit"


def _install_snapshot_defs(
    tmp_path: Path,
    monkeypatch,
    *,
    factors: tuple[str, ...],
    signal_globs: tuple[str, ...],
    strategy_file: str,
):
    factors_dir = tmp_path / "user_data" / "custom_factors"
    signals_dir = tmp_path / "user_data" / "custom_signals"
    strategy_dir = tmp_path / "strategies" / "custom"
    factors_dir.mkdir(parents=True)
    signals_dir.mkdir(parents=True)
    strategy_dir.mkdir(parents=True)
    custom_signals.seed_if_empty(tmp_path)
    for fid in factors:
        shutil.copy(SNAPSHOT / "custom_factors" / f"{fid}.json", factors_dir / f"{fid}.json")
    for glob in signal_globs:
        for src in sorted((SNAPSHOT / "custom_signals").glob(glob)):
            shutil.copy(src, signals_dir / src.name)
    shutil.copy(SNAPSHOT / "strategies" / strategy_file, strategy_dir / strategy_file)
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    pipeline.invalidate_custom_signals()
    custom_signals.invalidate_catalog_cache()
    loaded = factor_store.load_into_registry(tmp_path)
    assert set(factors) <= set(loaded)


def _panel(n_days: int = 90) -> pl.DataFrame:
    start = date(2024, 1, 1)
    dates = [start + timedelta(days=i) for i in range(n_days)]
    px = [10.0 + 0.01 * i for i in range(n_days)]
    return pl.DataFrame({
        "symbol": ["600001.SH"] * n_days,
        "date": dates,
        "open": px, "high": px, "low": px, "close": px,
        "volume": [100_000.0] * n_days,
        "amount": [1_000_000.0] * n_days,
        "raw_close": px, "raw_high": px, "raw_low": px,
    })


def _instruments() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600001.SH"], "name": ["普通股"],
        "limit_up": [11.0], "limit_down": [9.0],
    })


def _assert_signal_materialized(
    monkeypatch, tmp_path, *, factors, signal_globs, strategy_file, target, post_targets, pre_targets=(),
):
    with isolated_registry():
        _install_snapshot_defs(
            tmp_path, monkeypatch, factors=factors,
            signal_globs=signal_globs, strategy_file=strategy_file,
        )
        df = pipeline.compute_indicators(_panel())
        needed = {target, *post_targets, *pre_targets}
        df = pipeline.compute_signals(df, needed=needed)
        for col in pre_targets:
            assert col in df.columns, col
        assert target not in df.columns

        df = pipeline.compute_limit_signals(df, _instruments(), needed=needed)
        assert "limit_up_price" in df.columns
        for fid in factors:
            assert fid in df.columns, fid
        for col in (target, *post_targets):
            assert col in df.columns, col
            assert df[col].dtype == pl.Boolean


def test_p305_post_limit_signal_materializes_custom_factors(tmp_path, monkeypatch):
    _assert_signal_materialized(
        monkeypatch, tmp_path,
        factors=P305_FACTORS,
        signal_globs=("p305_four_signals_buy.json", "p118_exit_below_ma5.json"),
        strategy_file="p305_four_signals_reverse_check.py",
        target=P305_TARGET,
        post_targets=(),
    )


def test_p311_composite_post_limit_signal_materializes_custom_factors(tmp_path, monkeypatch):
    """复合 signal → 子信号依赖 limit_up_price/自定义因子 → 因子依赖 limit_up_price。"""
    _assert_signal_materialized(
        monkeypatch, tmp_path,
        factors=P311_FACTORS,
        signal_globs=("p311_*.json",),
        strategy_file="p311_limit_pullback_lian_yin.py",
        target=P311_TARGET,
        post_targets=(),
        pre_targets=(P311_EXIT,),
    )


@pytest.mark.parametrize(
    ("factor_names", "signal_globs", "strategy_file", "strategy_id", "target", "exit_col"),
    [
        (P305_FACTORS, ("p305_four_signals_buy.json", "p118_exit_below_ma5.json"),
         "p305_four_signals_reverse_check.py", "p305_four_signals_reverse_check", P305_TARGET, P305_EXIT),
        (P311_FACTORS, ("p311_*.json",),
         "p311_limit_pullback_lian_yin.py", "p311_limit_pullback_lian_yin", P311_TARGET, P311_EXIT),
    ],
)
def test_snapshot_strategy_load_panel_for_backtest_prepares_all_signal_columns(
    tmp_path, monkeypatch, factor_names, signal_globs, strategy_file, strategy_id, target, exit_col,
):
    with isolated_registry():
        _install_snapshot_defs(
            tmp_path, monkeypatch, factors=factor_names,
            signal_globs=signal_globs, strategy_file=strategy_file,
        )
        strategy = StrategyEngine(
            strategy_dirs=[tmp_path / "strategies" / "custom"],
        ).get(strategy_id)
        assert strategy.entry_signals == [target]
        assert strategy.exit_signals == [exit_col]
        plan = StrategyDependencyResolver().resolve(
            strategy,
            params={},
            basic_filter={"enabled": False},
            entry_signals=strategy.entry_signals,
            exit_signals=strategy.exit_signals,
        )

        panel = _panel(90)
        panel_lf = panel.lazy()
        monkeypatch.setattr(
            "app.backtest.engine.pl.scan_parquet",
            lambda path, *args, **kwargs: panel_lf,
        )
        instruments = _instruments()
        repo = types.SimpleNamespace(
            store=types.SimpleNamespace(data_dir=tmp_path),
            get_enriched_range=lambda *args, **kwargs: None,
            get_instruments_asset=lambda asset_type: instruments,
            get_historical_shares=lambda: pl.DataFrame(),
        )
        df = BacktestEngine(repo).load_panel_for_backtest(
            ["600001.SH"], panel["date"].min(), panel["date"].max(), plan,
            asset_type="stock",
        )
        for fid in factor_names:
            assert fid in df.columns, fid
        assert target in df.columns
        assert exit_col in df.columns
