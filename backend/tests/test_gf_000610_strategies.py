from __future__ import annotations

from datetime import date, timedelta
from pathlib import Path
import shutil

import polars as pl
import pytest

from app.backtest.strategy import StrategyBacktestService, StrategyDependencyResolver
from app.config import settings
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

SEED_DIR = Path(__file__).resolve().parents[1] / "app" / "strategy" / "seeds"


@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    """自包含 DATA_DIR + 内置信号种子，不依赖仓库 data/ 下的运行时文件。"""
    root = tmp_path / "data"
    monkeypatch.setattr(settings, "data_dir", root)
    from app.indicators import pipeline
    from app.strategy import custom_signals

    pipeline.invalidate_custom_signals()
    custom_signals.seed_if_empty(root)
    yield root
    pipeline.invalidate_custom_signals()


def _copy_strategies(data_dir: Path) -> Path:
    target = data_dir / "strategies" / "custom"
    target.mkdir(parents=True, exist_ok=True)
    for filename, _ in STRATEGY_IDS.values():
        shutil.copy(SEED_DIR / filename, target / filename)
    return target


@pytest.fixture
def strategy_dir(data_dir: Path):
    return _copy_strategies(data_dir)


def test_gf_000610_strategies_load_through_existing_engine(strategy_dir: Path):
    engine = StrategyEngine(strategy_dirs=[strategy_dir])

    for strategy_id, (filename, lookback) in STRATEGY_IDS.items():
        assert engine.has(strategy_id), filename
        strategy = engine.get(strategy_id)
        assert strategy.execution_backend == "python_history_legacy"
        assert strategy.lookback_days == lookback
        assert strategy.filter_history_fn is not None
        assert strategy.file_path == strategy_dir / filename

    assert not [
        error for error in engine.load_errors()
        if Path(error["file"]).name in {filename for filename, _ in STRATEGY_IDS.values()}
    ]


def test_gf_000610_source_formulas_accept_target_history_frame(strategy_dir: Path):
    engine = StrategyEngine(strategy_dirs=[strategy_dir])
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


def test_crash_day_dip_detects_each_crash_day_in_full_range(strategy_dir: Path):
    """filter_history 必须在整段区间逐日判定, 而非只看最后一天。

    回归: 旧实现用 df["date"].max() + tail()/last(), 回测整段传入时只有末日
    被判定, 区间中间的大跌日全被漏掉 ("在指定区间内未产生买入信号")。
    """
    engine = StrategyEngine(strategy_dirs=[strategy_dir])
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


def _volume_peak_panel() -> tuple[pl.DataFrame, date]:
    """构造一个在区间中段命中「放量双峰缩量企稳」的 30 日面板。

    命中条件只在中段某一天成立, 后续交易日已反弹/放量; 用于验证 filter_history
    按逐日滚动窗口判定, 而不是把整段区间末日条件套到所有日期。
    """
    start = date(2026, 1, 1)
    # 前 12 日横盘, 第 12 日放量冲高 (量峰/价峰), 随后缩量回调,
    # 第 20 日跌幅收窄企稳 (命中), 之后反弹使条件失效。
    closes = [100.0] * 12 + [109, 106, 103, 100, 97, 94, 91, 88] + [90, 92, 94, 96, 98, 99, 100, 99, 98, 97]
    rows = []
    for symbol, peak_amount, peak_high, momentum in (
        ("000001.SZ", 100e6, 110.0, 0.1),
        ("000002.SZ", 120e6, 120.0, 0.2),
    ):
        base_amount = 20e6 if symbol == "000001.SZ" else 25e6
        for i, close in enumerate(closes):
            prev = closes[i - 1] if i > 0 else close
            rows.append({
                "symbol": symbol,
                "name": symbol,
                "date": start + timedelta(days=i),
                "open": close,
                "high": peak_high if i == 12 else 100.0,
                "low": close,
                "close": close,
                "volume": 1_000_000.0,
                "amount": peak_amount if i == 12 else base_amount,
                "change_pct": close / prev - 1,
                "ma20": 99.0,
                "momentum_20d": momentum,
            })
    return pl.DataFrame(rows), start + timedelta(days=20)


def test_volume_peak_pullback_detects_midrange_day_not_range_tail(strategy_dir: Path):
    engine = StrategyEngine(strategy_dirs=[strategy_dir])
    strategy = engine.get("lab_volume_peak_pullback")
    panel, target = _volume_peak_panel()

    result = strategy.filter_history_fn(panel, {})

    assert sorted(result["date"].unique().to_list()) == [target]
    assert sorted(result["symbol"].unique().to_list()) == ["000001.SZ", "000002.SZ"]
    assert {"_shrink_pct", "_drawdown_pct", "_avg_amount_15"} <= set(result.columns)


@pytest.mark.parametrize("runtime_copy", [False, True], ids=["seed", "runtime"])
def test_volume_peak_pullback_scores_narrow_backtest_panel_from_resolved_dependencies(
    runtime_copy, data_dir: Path, tmp_path: Path,
):
    if runtime_copy:
        target_dir = data_dir / "strategies" / "custom"
    else:
        target_dir = tmp_path / "seed_strategy"
    target_dir.mkdir(parents=True, exist_ok=True)
    # 只拷贝目标策略, 避免加载整个 seeds 目录引入无关策略。
    shutil.copy(SEED_DIR / "volume_peak_pullback.py", target_dir / "volume_peak_pullback.py")
    engine = StrategyEngine(strategy_dirs=[target_dir])
    strategy = engine.get("lab_volume_peak_pullback")
    if runtime_copy:
        assert strategy.file_path == target_dir / "volume_peak_pullback.py"
        assert strategy.file_path.is_relative_to(data_dir)
    panel, target = _volume_peak_panel()

    plan = StrategyDependencyResolver().resolve(
        strategy,
        params={},
        basic_filter=strategy.basic_filter,
        entry_signals=strategy.entry_signals,
        exit_signals=strategy.exit_signals,
    )
    available = (
        set(plan.base_columns) | set(plan.indicator_columns)
        | set(plan.instrument_columns)
    )
    assert {"amount", "change_pct", "ma20"} <= available
    # 模拟回测按依赖计划装配出的窄面板: 只保留解析计划声明的列。
    narrow = panel.select(sorted(available & set(panel.columns)))
    service = StrategyBacktestService(engine=None, strategy_engine=None)  # type: ignore[arg-type]

    scored, candidate, _, _ = service._evaluate_panel_decisions(
        narrow, strategy, {}, {}, strategy.basic_filter, [], [],
    )

    hits = scored.filter(candidate)
    assert set(hits["date"].to_list()) == {target}
    scores = dict(zip(hits["symbol"].to_list(), hits["score"].to_list(), strict=True))
    # 四个评分项均参与截面归一化 (若 _shrink/_drawdown/_avg_amount 被丢弃,
    # 只剩 momentum_20d 时分数会是 A=0, B=100)。A: shrink=0.8, drawdown=9/110,
    # avg=25.333M, momentum=0.1; B: shrink=0.7917, drawdown=0.25, avg=31.333M,
    # momentum=0.2, 按 0.3/0.3/0.2/0.2 权重得到 30 / 70。
    assert scores == pytest.approx({"000001.SZ": 30.0, "000002.SZ": 70.0})
    assert "_shrink_pct" not in scored.columns
