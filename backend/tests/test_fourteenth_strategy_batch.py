"""第十四批策略（P-108/P-115/P-153/P-154/P-166/P-167/P-173）因子、信号、策略快照测试。"""
from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.config import settings
from app.factors.registry import get_factor, isolated_registry
from app.indicators.pipeline import compute_indicators
from app.services import definition_duplicates, resource_bundle
from app.strategy import custom_signals
from app.strategy.engine import StrategyEngine
from app.strategy.strategy_seeds import seed_missing_builtins

PREFIXES = ("p108_", "p115_", "p153_", "p154_", "p166_", "p167_", "p173_", "uf_p115_", "uf_p153_", "uf_p166_", "uf_p167_", "uf_p173_")
STRATEGY_IDS = {
    "p153_trend_stock_formula",
    "p108_volume_ratio_rules",
    "p115_five_bottom_patterns",
    "p154_short_term_ma_rules",
    "p167_first_board_range_breakout",
    "p166_accumulation_patterns",
    "p173_cross_star_confirmation",
}


def _snapshot_signals() -> list[dict]:
    return [
        json.loads(p.read_text(encoding="utf-8"))
        for p in sorted((resource_bundle._PROJECT_SNAPSHOT / "custom_signals").glob("*.json"))
        if p.stem.startswith(tuple(x for x in PREFIXES if not x.startswith("uf_")))
    ]


def _snapshot_factors() -> set[str]:
    return {
        p.stem for p in (resource_bundle._PROJECT_SNAPSHOT / "custom_factors").glob("*.json")
        if p.stem.startswith(tuple(x for x in PREFIXES if x.startswith("uf_")))
    }


def _import_batch(tmp_path: Path, monkeypatch) -> list[dict]:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    assert custom_signals.seed_if_empty(tmp_path) == 31
    signals = _snapshot_signals()
    factors = _snapshot_factors()
    for kind, ids in (("factor", factors), ("signal", {s["id"] for s in signals}), ("strategy", STRATEGY_IDS)):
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


def test_fourteenth_batch_not_startup_seeded(tmp_path):
    custom_signals.seed_if_empty(tmp_path)
    seed_missing_builtins(tmp_path)
    assert not any((tmp_path / "user_data" / "custom_factors" / f"{fid}.json").exists() for fid in _snapshot_factors())
    assert not any((tmp_path / "user_data" / "custom_signals" / f"{s['id']}.json").exists() for s in _snapshot_signals())
    assert not any((tmp_path / "strategies" / "custom" / f"{sid}.py").exists() for sid in STRATEGY_IDS)


def test_fourteenth_batch_import_compiles_factors_signals_and_strategies(tmp_path, monkeypatch):
    with isolated_registry():
        signals = _import_batch(tmp_path, monkeypatch)
        factors = _snapshot_factors()
        assert len(signals) == 26
        assert len(factors) == 15
        for sig in signals:
            custom_signals.validate(sig)
        for fid in factors:
            assert get_factor(fid) is not None

        sigs = custom_signals.load_all(tmp_path)
        exprs = custom_signals.build_expressions(sigs, catalog={s["id"]: s for s in sigs})
        target_cols = {custom_signals.resolve_column(s) for s in signals}
        assert target_cols <= set(exprs), sorted(target_cols - set(exprs))

        rows = []
        d0 = date(2024, 1, 1)
        for i in range(460):
            close = round(10 + 0.02 * i + 1.4 * math.sin(i * 0.29), 2)
            rows.append({
                "symbol": "600000.SH", "date": d0 + timedelta(days=i),
                "open": close - 0.05, "high": close + 0.15, "low": close - 0.15,
                "close": close, "volume": 1000.0 + (i % 7) * 100.0,
                "amount": close * 1000.0, "raw_close": close, "turnover_rate": 0.06,
                "raw_high": close + 0.15, "raw_low": close - 0.15,
            })
        panel = compute_indicators(pl.DataFrame(rows))
        panel = panel.with_columns([pl.lit(1001.0).alias("limit_up_price"), pl.lit(0.1).alias("limit_down_price")])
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
        # 快照全量重复诊断不应新增重复组
        snapshot_sigs = custom_signals.load_all(resource_bundle._PROJECT_SNAPSHOT / "custom_signals")
        snapshot_factors = {
            p.stem: json.loads(p.read_text(encoding="utf-8"))
            for p in (resource_bundle._PROJECT_SNAPSHOT / "custom_factors").glob("*.json")
        }
        assert definition_duplicates.duplicate_groups("signal", snapshot_sigs) == []
        assert definition_duplicates.duplicate_groups("factor", list(snapshot_factors.values())) == []
        strategy_defs = [
            definition_duplicates.strategy_definition_from_runtime(item)
            for item in engine.strategy_definitions()
        ]
        assert definition_duplicates.duplicate_groups("strategy", strategy_defs) == []
