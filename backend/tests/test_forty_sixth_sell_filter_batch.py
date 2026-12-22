"""第四十六批纯卖出规则（P-032）因子与信号快照测试。"""
from __future__ import annotations

import json, math
from datetime import date, timedelta
from pathlib import Path
import polars as pl
from app.config import settings
from app.factors.registry import get_factor, isolated_registry
from app.indicators.pipeline import compute_indicators
from app.services import definition_duplicates, resource_bundle
from app.strategy import custom_signals
from app.strategy.strategy_seeds import seed_missing_builtins

SIGNAL_PREFIXES = ("p032_",)
FACTOR_PREFIXES = ("uf_p032_",)

def _snapshot_signals():
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((resource_bundle._PROJECT_SNAPSHOT / "custom_signals").glob("*.json")) if p.stem.startswith(SIGNAL_PREFIXES)]

def _snapshot_factors():
    return {p.stem for p in (resource_bundle._PROJECT_SNAPSHOT / "custom_factors").glob("*.json") if p.stem.startswith(FACTOR_PREFIXES)}

def _import_batch(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    assert custom_signals.seed_if_empty(tmp_path) == 31
    signals, factors = _snapshot_signals(), _snapshot_factors()
    for kind, ids in (("factor", factors), ("signal", {s["id"] for s in signals})):
        preview = resource_bundle.inspect_project_definitions()
        available = {e["id"] for e in preview["entries"] if e["kind"] == kind and e["action"] == "create" and not e["issues"]}
        selected = sorted(ids & available)
        if selected:
            resource_bundle.apply_project_definitions(kind, selected, preview["revision"], refresh=lambda: None)
    return signals

def test_forty_sixth_batch_not_startup_seeded(tmp_path):
    custom_signals.seed_if_empty(tmp_path)
    seed_missing_builtins(tmp_path)
    assert not any((tmp_path / "user_data" / "custom_factors" / f"{fid}.json").exists() for fid in _snapshot_factors())
    assert not any((tmp_path / "user_data" / "custom_signals" / f"{s['id']}.json").exists() for s in _snapshot_signals())

def test_forty_sixth_batch_import_compiles(tmp_path, monkeypatch):
    with isolated_registry():
        signals = _import_batch(tmp_path, monkeypatch)
        factors = _snapshot_factors()
        assert len(signals) == 2 and len(factors) == 2
        for sig in signals:
            custom_signals.validate(sig)
        for fid in factors:
            assert get_factor(fid) is not None
        sigs = custom_signals.load_all(tmp_path)
        exprs = custom_signals.build_expressions(sigs, catalog={s["id"]: s for s in sigs})
        target_cols = {custom_signals.resolve_column(s) for s in signals}
        assert target_cols <= set(exprs)
        d0 = date(2024, 1, 1)
        rows = []
        for i in range(260):
            close = round(20 - 0.03 * i + 0.8 * math.sin(i * 0.3), 2)
            rows.append({"symbol":"600000.SH","date":d0+timedelta(days=i),"open":close-0.05,"high":close+0.15,"low":close-0.15,"close":close,"volume":1000.0+(i%7)*100.0,"amount":close*1000.0,"raw_close":close,"turnover_rate":0.06,"raw_high":close+0.15,"raw_low":close-0.15})
        panel = compute_indicators(pl.DataFrame(rows)).with_columns([pl.lit(1001.0).alias("limit_up_price"),pl.lit(0.1).alias("limit_down_price"),pl.lit(0).alias("consecutive_limit_ups")])
        panel = custom_signals.materialize_factor_columns(panel, exprs, needed=target_cols)
        out = custom_signals.inject(panel, exprs, needed=target_cols)
        for col in target_cols:
            assert col in out.columns and out[col].dtype == pl.Boolean
        snapshot_sigs = custom_signals.load_all(resource_bundle._PROJECT_SNAPSHOT / "custom_signals")
        snapshot_factors = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in (resource_bundle._PROJECT_SNAPSHOT / "custom_factors").glob("*.json")}
        assert definition_duplicates.duplicate_groups("signal", snapshot_sigs) == []
        assert definition_duplicates.duplicate_groups("factor", list(snapshot_factors.values())) == []
