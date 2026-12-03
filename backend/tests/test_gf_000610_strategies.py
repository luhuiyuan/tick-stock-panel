from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path

import polars as pl

from app.strategy.engine import StrategyEngine


STRATEGY_IDS = {
    "lab_single_yang_holds": ("single_yang_holds.py", 20),
    "lab_dapandibufantan": ("dapandibufantan.py", 20),
    "lab_strong_breakout_consolidation": ("strong_breakout_consolidation.py", 15),
    "lab_surge_accel_pullback": ("surge_accel_pullback.py", 15),
    "lab_surge_bias_pullback": ("surge_bias_pullback.py", 13),
    "lab_crash_day_dip": ("crash_day_dip.py", 21),
    "lab_volume_peak_pullback": ("volume_peak_pullback.py", 15),
}

CUSTOM_DIR = Path(__file__).resolve().parents[2] / "data" / "strategies" / "custom"


def test_gf_000610_strategies_load_through_existing_engine():
    engine = StrategyEngine(strategy_dirs=[CUSTOM_DIR])

    for strategy_id, (filename, lookback) in STRATEGY_IDS.items():
        assert engine.has(strategy_id), filename
        strategy = engine.get(strategy_id)
        assert strategy.execution_backend == "python_history_legacy"
        assert strategy.lookback_days == lookback
        assert strategy.filter_history_fn is not None
        assert strategy.file_path == CUSTOM_DIR / filename

    assert not [
        error for error in engine.load_errors()
        if Path(error["file"]).name in {filename for filename, _ in STRATEGY_IDS.values()}
    ]


def test_gf_000610_source_formulas_accept_target_history_frame():
    engine = StrategyEngine(strategy_dirs=[CUSTOM_DIR])
    rows = []
    start = date(2026, 1, 1)
    for i in range(30):
        close = 100.0 + i * 0.2
        rows.append({
            "symbol": "000001.SZ",
            "date": start + timedelta(days=i),
            "open": close - 0.1,
            "high": close + 0.5,
            "low": close - 0.5,
            "close": close,
            "volume": 1_000_000.0 + i * 1_000,
            "amount": 100_000_000.0 + i * 100_000,
            "change_pct": 0.002,
            "ma20": close - 0.3,
            "boll_lower": close - 3.0,
            "float_shares": 2_000_000_000.0,
        })
    panel = pl.DataFrame(rows)

    for strategy_id in STRATEGY_IDS:
        strategy = engine.get(strategy_id)
        result = strategy.filter_history_fn(panel, {})
        assert isinstance(result, pl.DataFrame), strategy_id
        assert "symbol" in result.columns and "date" in result.columns


def test_crash_day_dip_detects_each_crash_day_in_full_range():
    """filter_history 必须在整段区间逐日判定, 而非只看最后一天。

    回归: 旧实现用 df["date"].max() + tail()/last(), 回测整段传入时只有末日
    被判定, 区间中间的大跌日全被漏掉 ("在指定区间内未产生买入信号")。
    """
    engine = StrategyEngine(strategy_dirs=[CUSTOM_DIR])
    strategy = engine.get("lab_crash_day_dip")

    start = date(2026, 1, 1)
    crash_day = start + timedelta(days=25)  # 区间中间的大跌日, 且过了预热窗口
    rows = []
    for s in range(3):
        for i in range(40):
            d = start + timedelta(days=i)
            # 暴跌日三只分别 -6% / -10% / -14%, 中位数 -10%;
            # rel_extra=2% 时只有 -14% 满足 <= -12%。
            chg = [-0.06, -0.10, -0.14][s] if d == crash_day else 0.001
            rows.append({
                "symbol": f"{s:06d}.SZ",
                "date": d,
                "close": 100.0 + i,
                "high": 101.0 + i,
                "low": 99.0 + i,
                "amount": 2e8,
                "change_pct": chg,
            })
    panel = pl.DataFrame(rows)
    params = {
        "crash_median": -3.0,
        "drop_min": 6.0,
        "rel_extra": 2.0,
        "prior_trend_min": 0.0,
        "avg_amount_min": 1.0,
    }

    result = strategy.filter_history_fn(panel, params)

    hit_dates = sorted(set(result["date"].to_list())) if not result.is_empty() else []
    assert crash_day in hit_dates, f"区间中间的大跌日 {crash_day} 未被识别: {hit_dates}"
    # 只有跌幅深于中位数 2pp 的那只 (-14%) 命中
    assert result.height == 1
    assert result["symbol"][0] == "000002.SZ"
