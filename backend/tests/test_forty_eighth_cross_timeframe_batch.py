"""第四十八批跨周期策略（P-007/P-023/P-069）及周月特征对齐测试。"""
from __future__ import annotations

import json, math
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.config import settings
from app.factors.registry import get_factor, isolated_registry
from app.services import definition_duplicates, resource_bundle
from app.services.timeframe_data import attach_higher_timeframe_features
from app.strategy import custom_signals
from app.strategy.engine import StrategyEngine

SIGNAL_PREFIXES = ("p007_", "p069_", "p023_")
FACTOR_PREFIXES = ("uf_mtf_", "uf_p007_", "uf_p069_")
STRATEGY_IDS = {"p007_week_switch_daily_golden", "p069_weekly_select_daily_timing", "p023_month_week_day_alignment"}


def _snapshot_signals():
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((resource_bundle._PROJECT_SNAPSHOT / "custom_signals").glob("*.json")) if p.stem.startswith(SIGNAL_PREFIXES)]


def _snapshot_factors():
    return {p.stem for p in (resource_bundle._PROJECT_SNAPSHOT / "custom_factors").glob("*.json") if p.stem.startswith(FACTOR_PREFIXES)}


def _import_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    signals, factors = _snapshot_signals(), _snapshot_factors()
    for kind, ids in (("factor", factors), ("signal", {s["id"] for s in signals})):
        preview = resource_bundle.inspect_project_definitions()
        available = {e["id"] for e in preview["entries"] if e["kind"] == kind and e["action"] == "create" and not e["issues"]}
        selected = sorted(ids & available)
        if selected:
            resource_bundle.apply_project_definitions(kind, selected, preview["revision"], refresh=lambda: None)
    return signals


def _daily_panel(n: int = 420) -> pl.DataFrame:
    d0 = date(2023, 1, 1)
    rows = []
    for i in range(n):
        d = d0 + timedelta(days=i)
        if d.weekday() >= 5:
            continue
        close = 10 + 0.02 * i + math.sin(i * 0.15)
        rows.append({
            "symbol": "600000.SH", "date": d, "open": close - 0.05,
            "high": close + 0.2, "low": close - 0.2, "close": close,
            "volume": 1000.0 + 50 * math.sin(i * 0.2) + i,
            "amount": 5e8, "raw_close": close, "raw_high": close + 0.2,
            "raw_low": close - 0.2, "turnover_rate": 0.01,
        })
    return pl.DataFrame(rows)


def test_cross_timeframe_features_use_only_completed_periods():
    daily = _daily_panel(160)
    enriched = attach_higher_timeframe_features(daily)
    # 2023-06-07 是周三，只能看到 6 月 2 日（上周五）结束的周线，不能看到本周五收盘。
    row = enriched.filter(pl.col("date") == date(2023, 6, 7)).row(0, named=True)
    week_rows = daily.filter((pl.col("date") <= date(2023, 6, 4)) & (pl.col("date") >= date(2023, 5, 29)))
    assert row["w_close"] == week_rows["close"].last()
    # 月线同理：6 月中旬只能看到 5 月结束的月线。
    assert row["m_close"] == daily.filter((pl.col("date") <= date(2023, 5, 31)) & (pl.col("date") >= date(2023, 5, 1)))["close"].last()


def test_forty_eighth_batch_counts_and_no_new_duplicates():
    signals, factors = _snapshot_signals(), _snapshot_factors()
    assert len(signals) == 4
    assert len(factors) == 7
    all_signals = [json.loads(p.read_text(encoding="utf-8")) for p in (resource_bundle._PROJECT_SNAPSHOT / "custom_signals").glob("*.json")]
    all_factors = [json.loads(p.read_text(encoding="utf-8")) for p in (resource_bundle._PROJECT_SNAPSHOT / "custom_factors").glob("*.json")]
    new_sig_ids = {s["id"] for s in signals}
    assert not any(new_sig_ids & {i["id"] for i in g["items"]} for g in definition_duplicates.duplicate_groups("signal", all_signals))
    assert not any(factors & {i["id"] for i in g["items"]} for g in definition_duplicates.duplicate_groups("factor", all_factors))


def test_forty_eighth_batch_materializes_on_daily_with_aligned_features(tmp_path, monkeypatch):
    from app.indicators.pipeline import compute_indicators
    with isolated_registry():
        signals = _import_batch(tmp_path, monkeypatch)
        for sig in signals:
            custom_signals.validate(sig)
        for fid in _snapshot_factors():
            assert get_factor(fid) is not None
        panel = compute_indicators(attach_higher_timeframe_features(_daily_panel(420)))
        sigs = custom_signals.load_all(tmp_path)
        exprs = custom_signals.build_expressions(sigs, catalog={s["id"]: s for s in sigs})
        target_cols = {custom_signals.resolve_column(s) for s in signals}
        assert target_cols <= set(exprs)
        panel = custom_signals.materialize_factor_columns(panel, exprs, needed=target_cols)
        out = custom_signals.inject(panel, exprs, needed=target_cols)
        for col in target_cols:
            assert col in out.columns and out[col].dtype == pl.Boolean


def test_forty_eighth_strategies_declare_mtf_dependencies():
    engine = StrategyEngine(strategy_dirs=[resource_bundle._PROJECT_SNAPSHOT / "strategies"])
    for sid in STRATEGY_IDS:
        strategy = engine.get(sid)
        assert strategy.meta["timeframes"] == ["1d"]
        assert strategy.execution_backend == "polars_expr"
        assert any(f.startswith("uf_mtf_") for f in strategy.required_features)
        assert strategy.entry_signals and strategy.exit_signals
