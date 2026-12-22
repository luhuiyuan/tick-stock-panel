"""涨停形态与趋势确认批次（P-005/P-048/P-055/P-067/P-139）快照测试。"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.config import settings
from app.factors.registry import get_factor, isolated_registry
from app.indicators.pipeline import compute_indicators
from app.services import resource_bundle
from app.strategy import custom_signals
from app.strategy.engine import StrategyEngine
from app.strategy.strategy_seeds import seed_missing_builtins

PREFIXES = ("p005_", "p048_", "p055_", "p067_", "p139_")
FACTOR_IDS = {
    "uf_p048_body_abs",
    "uf_p067_body_ratio",
    "uf_p067_limit_body_mid",
    "uf_p055_vol_ratio_prev",
    "uf_p067_range_position_60",
    "uf_p005_ma_band_width",
    "uf_p005_prev_box_high_20",
    "uf_p067_limit_body_mid",
    "uf_p055_vol_ratio_prev",
    "uf_p139_ma10_slope_1d",
}
STRATEGY_IDS = {
    "p005_ma_convergence_breakout",
    "p048_limit_up_double_yin",
    "p055_big_yang_verify",
    "p067_limit_up_doji",
    "p139_macd_ma10_rebound",
}


def _snapshot_signals() -> list[dict]:
    out = []
    for path in sorted((resource_bundle._PROJECT_SNAPSHOT / "custom_signals").glob("*.json")):
        if path.stem.startswith(PREFIXES):
            out.append(json.loads(path.read_text(encoding="utf-8")))
    return out


def _import_batch(tmp_path: Path, monkeypatch) -> list[dict]:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    assert custom_signals.seed_if_empty(tmp_path) == 31
    signals = _snapshot_signals()
    for kind, ids in (("factor", FACTOR_IDS), ("signal", {s["id"] for s in signals}), ("strategy", STRATEGY_IDS)):
        preview = resource_bundle.inspect_project_definitions()
        available = {
            e["id"] for e in preview["entries"]
            if e["kind"] == kind and e["action"] == "create" and not e["issues"]
        }
        selected = sorted(ids & available)
        if selected:
            resource_bundle.apply_project_definitions(
                kind, selected, preview["revision"], refresh=lambda: None,
            )
    return signals


def test_third_batch_not_startup_seeded(tmp_path):
    custom_signals.seed_if_empty(tmp_path)
    seed_missing_builtins(tmp_path)
    assert not any((tmp_path / "user_data" / "custom_factors" / f"{fid}.json").exists() for fid in FACTOR_IDS)
    assert not any((tmp_path / "user_data" / "custom_signals" / f"{s['id']}.json").exists() for s in _snapshot_signals())
    assert not any((tmp_path / "strategies" / "custom" / f"{sid}.py").exists() for sid in STRATEGY_IDS)


def test_third_batch_import_compiles_factors_signals_and_strategies(tmp_path, monkeypatch):
    with isolated_registry():
        signals = _import_batch(tmp_path, monkeypatch)
        assert len(signals) == 22
        for sig in signals:
            custom_signals.validate(sig)
        for fid in FACTOR_IDS:
            assert get_factor(fid) is not None

        sigs = custom_signals.load_all(tmp_path)
        exprs = custom_signals.build_expressions(sigs, catalog={s["id"]: s for s in sigs})
        target_cols = {custom_signals.resolve_column(s) for s in signals}
        assert target_cols <= set(exprs), sorted(target_cols - set(exprs))

        rows = []
        d0 = date(2025, 1, 1)
        for i in range(320):
            close = round(10 + 0.02 * i + 1.2 * math.sin(i * 0.33), 2)
            rows.append({
                "symbol": "600000.SH", "date": d0 + timedelta(days=i),
                "open": close - 0.05, "high": close + 0.15, "low": close - 0.15,
                "close": close, "volume": 1000.0 + (i % 7) * 100.0,
                "amount": close * 1000.0, "raw_close": close,
                "raw_high": close + 0.15, "raw_low": close - 0.15,
            })
        panel = compute_indicators(pl.DataFrame(rows))
        panel = panel.with_columns([
            pl.lit(1001.0).alias("limit_up_price"), pl.lit(0.1).alias("limit_down_price"),
        ])
        panel = custom_signals.materialize_factor_columns(panel, exprs, needed=target_cols)
        out = custom_signals.inject(panel, exprs, needed=target_cols)
        for col in target_cols:
            assert col in out.columns
            assert out[col].dtype == pl.Boolean

        dirs = [tmp_path / "strategies" / sub for sub in ("custom", "ai", "composite")]
        engine = StrategyEngine(strategy_dirs=dirs)
        sig_cols = {custom_signals.resolve_column(s) for s in sigs}
        for sid in STRATEGY_IDS:
            s = engine.get(sid)
            assert s.execution_backend == "polars_expr"
            assert s.entry_signals and set(s.entry_signals) <= sig_cols
            assert s.exit_signals and set(s.exit_signals) <= sig_cols
            assert s.meta["id"] == sid
            assert s.stop_loss < 0 and s.max_hold_days > 0
