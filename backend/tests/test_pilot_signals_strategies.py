"""试点信号与策略快照的导入、编译和加载测试。

试点资产随项目定义快照分发，用户通过现有“导入项目信号/策略”手动补齐，
不再由启动种子自动写入数据目录。
"""
from __future__ import annotations

from pathlib import Path

import polars as pl

from app.config import settings
from app.indicators.pipeline import compute_indicators
from app.services import resource_bundle
from app.strategy import custom_signals
from app.strategy.engine import StrategyEngine
from app.strategy.strategy_seeds import seed_missing_builtins

PILOT_PREFIXES = ("p020_", "p024_", "p092_", "p142_", "p304_")
PILOT_STRATEGY_FILES = {
    "p020_ma60_macd_resonance.py",
    "p024_rsi7_zone_reversal.py",
    "p092_macd_boll_resonance.py",
    "p142_limit_up_pullback.py",
    "p304_ha_ema200_stochrsi.py",
}


def _snapshot_pilot_signals() -> list[dict]:
    import json

    out = []
    for path in sorted((resource_bundle._PROJECT_SNAPSHOT / "custom_signals").glob("*.json")):
        if path.stem.startswith(PILOT_PREFIXES):
            out.append(json.loads(path.read_text(encoding="utf-8")))
    return out


def _import_pilots(tmp_path: Path, monkeypatch) -> list[dict]:
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    assert custom_signals.seed_if_empty(tmp_path) == 31
    pilot_signals = _snapshot_pilot_signals()
    pilot_ids = {s["id"] for s in pilot_signals}
    strategy_ids = {name[:-3] for name in PILOT_STRATEGY_FILES}
    for kind, ids in (("signal", pilot_ids), ("strategy", strategy_ids)):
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
    return pilot_signals


def test_pilot_definitions_are_not_startup_seeded(tmp_path):
    custom_signals.seed_if_empty(tmp_path)
    seed_missing_builtins(tmp_path)
    pilot_ids = {s["id"] for s in _snapshot_pilot_signals()}
    assert len(pilot_ids) == 31
    assert not any((tmp_path / "user_data" / "custom_signals" / f"{sid}.json").exists() for sid in pilot_ids)
    assert not any((tmp_path / "strategies" / "custom" / name).exists() for name in PILOT_STRATEGY_FILES)


def test_pilot_signals_import_validate_and_compile(tmp_path, monkeypatch):
    pilot_signals = _import_pilots(tmp_path, monkeypatch)
    ids = {s["id"] for s in pilot_signals}
    assert len(ids) == 31
    assert {p.stem for p in (tmp_path / "user_data" / "custom_signals").glob("*.json")} >= ids
    for sig in pilot_signals:
        custom_signals.validate(sig)

    sigs = custom_signals.load_all(tmp_path)
    exprs = custom_signals.build_expressions(sigs, catalog={s["id"]: s for s in sigs})
    pilot_cols = {custom_signals.resolve_column(s) for s in pilot_signals}
    assert pilot_cols <= set(exprs), sorted(pilot_cols - set(exprs))

    # 300 根带波动的日线: 验证新增指标字段和所有信号列都能实际求值
    rows = []
    import math
    from datetime import date, timedelta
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
        pl.lit(close * 1.1).alias("limit_up_price"),
        pl.lit(close * 0.9).alias("limit_down_price"),
    ])
    out = custom_signals.materialize_factor_columns(panel, exprs, needed=pilot_cols)
    out = custom_signals.inject(out, exprs, needed=pilot_cols)
    missing = pilot_cols - set(out.columns)
    assert not missing, f"信号列缺失(依赖未解析): {sorted(missing)}"
    for col in pilot_cols:
        assert out[col].dtype == pl.Boolean
        # 前几根因回看窗口/暖机可能为空，但主体必须有可判定的布尔值
        assert out[col].null_count() < out.height


def test_pilot_strategies_load_and_reference_signals(tmp_path, monkeypatch):
    _import_pilots(tmp_path, monkeypatch)
    dirs = [tmp_path / "strategies" / sub for sub in ("custom", "ai", "composite")]
    engine = StrategyEngine(strategy_dirs=dirs)
    sigs = custom_signals.load_all(tmp_path)
    sig_cols = {custom_signals.resolve_column(s) for s in sigs}
    for filename in sorted(PILOT_STRATEGY_FILES):
        sid = filename[:-3]
        s = engine.get(sid)
        assert s.execution_backend == "polars_expr"
        assert s.entry_signals and set(s.entry_signals) <= sig_cols
        assert s.exit_signals and set(s.exit_signals) <= sig_cols
        # 模块参数与风控常量存在
        assert s.meta["id"] == sid
        assert s.stop_loss is not None and s.stop_loss < 0
        assert s.max_hold_days is not None and s.max_hold_days > 0