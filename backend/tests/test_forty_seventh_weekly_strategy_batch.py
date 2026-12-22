"""第四十七批周线策略（P-011/P-017、P-131/P-265）因子、信号、策略快照测试。"""
from __future__ import annotations

import json, math
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.config import settings
from app.factors.registry import get_factor, isolated_registry
from app.indicators.pipeline import compute_indicators
from app.services import definition_duplicates, resource_bundle
from app.services.timeframe_data import resample_daily_bars
from app.strategy import custom_signals
from app.strategy.engine import StrategyEngine

SIGNAL_PREFIXES = ("p011_", "p131_")
FACTOR_PREFIXES = ("uf_p011_", "uf_p131_")
STRATEGY_IDS = {"p011_weekly_three_buy_points", "p131_weekly_five_signals"}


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


def _weekly_panel():
    d0 = date(2023, 1, 1)
    rows = []
    for i in range(520):
        d = d0 + timedelta(days=i)
        if d.weekday() >= 5:
            continue
        close = 10 + 0.02 * i + math.sin(i * 0.2)
        rows.append({
            "symbol": "600000.SH", "date": d, "open": close - 0.05,
            "high": close + 0.2, "low": close - 0.2, "close": close,
            "volume": 1000.0 + 20 * math.sin(i * 0.1) + i,
            "amount": 5e8, "raw_close": close, "raw_high": close + 0.2,
            "raw_low": close - 0.2, "turnover_rate": 0.01,
        })
    daily = pl.DataFrame(rows)
    return compute_indicators(resample_daily_bars(daily, "1w"))


def test_forty_seventh_batch_snapshot_counts_and_duplicates():
    signals, factors = _snapshot_signals(), _snapshot_factors()
    assert len(signals) == 8
    assert len(factors) == 8
    all_signals = [json.loads(p.read_text(encoding="utf-8")) for p in (resource_bundle._PROJECT_SNAPSHOT / "custom_signals").glob("*.json")]
    all_factors = [json.loads(p.read_text(encoding="utf-8")) for p in (resource_bundle._PROJECT_SNAPSHOT / "custom_factors").glob("*.json")]
    new_sig_ids = {s["id"] for s in signals}
    new_factor_ids = set(factors)
    assert not any(new_sig_ids & {i["id"] for i in g["items"]} for g in definition_duplicates.duplicate_groups("signal", all_signals))
    assert not any(new_factor_ids & {i["id"] for i in g["items"]} for g in definition_duplicates.duplicate_groups("factor", all_factors))


def test_forty_seventh_batch_imports_and_materializes_on_weekly(tmp_path, monkeypatch):
    with isolated_registry():
        signals = _import_batch(tmp_path, monkeypatch)
        for sig in signals:
            custom_signals.validate(sig)
        for fid in _snapshot_factors():
            assert get_factor(fid) is not None
        sigs = custom_signals.load_all(tmp_path)
        exprs = custom_signals.build_expressions(sigs, catalog={s["id"]: s for s in sigs})
        target_cols = {custom_signals.resolve_column(s) for s in signals}
        assert target_cols <= set(exprs)
        panel = _weekly_panel()
        panel = custom_signals.materialize_factor_columns(panel, exprs, needed=target_cols)
        out = custom_signals.inject(panel, exprs, needed=target_cols)
        for col in target_cols:
            assert col in out.columns and out[col].dtype == pl.Boolean


def test_forty_seventh_strategies_are_weekly_and_loadable():
    engine = StrategyEngine(strategy_dirs=[resource_bundle._PROJECT_SNAPSHOT / "strategies"])
    for sid in STRATEGY_IDS:
        strategy = engine.get(sid)
        assert strategy.meta["timeframes"] == ["1w"]
        assert strategy.execution_backend == "polars_expr"
        assert strategy.entry_signals and strategy.exit_signals
