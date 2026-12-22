from __future__ import annotations

from datetime import date, timedelta
from types import SimpleNamespace

import polars as pl

from app.backtest.engine import BacktestEngine
from app.backtest.strategy import StrategyBacktestConfig, StrategyBacktestService
from app.strategy.engine import StrategyDef


class _StrategyEngineStub:
    def __init__(self, strategy: StrategyDef) -> None:
        self.strategy = strategy

    def get(self, strategy_id: str) -> StrategyDef:
        return self.strategy


def _daily_panel(n_days: int = 120) -> pl.DataFrame:
    rows = []
    d = date(2024, 1, 1)
    i = 0
    while len(rows) < n_days:
        if d.weekday() < 5:
            close = 10.0 + i * 0.1
            rows.append({
                "symbol": "600000.SH", "name": "测试股", "date": d,
                "open": close - 0.1, "high": close + 0.2, "low": close - 0.2,
                "close": close, "volume": 1000.0 + i, "amount": 5e8,
                "raw_close": close, "raw_high": close + 0.2, "raw_low": close - 0.2,
                "total_shares": 1e9, "float_shares": 1e9,
            })
            i += 1
        d += timedelta(days=1)
    return pl.DataFrame(rows)


def _weekly_strategy(timeframe: str = "1w") -> StrategyDef:
    return StrategyDef(
        meta={
            "id": "weekly_demo", "name": "周线演示", "scoring": {}, "params": [],
            "timeframes": [timeframe], "limit": 100,
        },
        basic_filter={"enabled": False},
        entry_signals=[], exit_signals=[],
        stop_loss=None, trailing_stop=None,
        trailing_take_profit_activate=None, trailing_take_profit_drawdown=None,
        max_hold_days=1,
        filter_fn=lambda df, params: pl.col("close") > pl.col("ma5"),
        filter_history_fn=None, lookback_days=1, source="custom", file_path=None,
    )


import pytest


@pytest.mark.parametrize("timeframe", ["1w", "1M"])
def test_period_backtest_resamples_panel_and_executes(timeframe):
    panel = _daily_panel(180)
    engine = BacktestEngine(repo=None)  # type: ignore[arg-type]
    engine.load_panel_for_backtest = lambda symbols, s, e, plan, asset_type="stock": panel  # type: ignore[method-assign]
    service = StrategyBacktestService(engine=engine, strategy_engine=_StrategyEngineStub(_weekly_strategy(timeframe)))
    start = date(2024, 6, 1)
    end = date(2024, 8, 1)
    result = service.run(StrategyBacktestConfig(
        strategy_id="weekly_demo", symbols=None, start=start, end=end,
        mode="full", entry_fill="open_t+1", exit_fill="open_t+1",
        fees_pct=0, slippage_bps=0, holding_days=1,
    ))
    assert result.error is None
    assert result.stats["n_trades"] > 0
    # 周期信号日期使用该周期最后一个交易日，成交发生在下一根周期K。
    for trade in result.trades:
        entry = date.fromisoformat(trade["entry_date"])
        assert entry.weekday() < 5


def test_period_backtest_rejects_daily_only_options():
    engine = BacktestEngine(repo=None)  # type: ignore[arg-type]
    engine.load_panel_for_backtest = lambda *a, **k: _daily_panel(20)  # type: ignore[method-assign]
    service = StrategyBacktestService(engine=engine, strategy_engine=_StrategyEngineStub(_weekly_strategy()))
    result = service.run(StrategyBacktestConfig(
        strategy_id="weekly_demo", symbols=None,
        start=date(2024, 1, 1), end=date(2024, 2, 1),
        mode="position", minute_fill=True,
    ))
    assert result.error and "分钟K成交" in result.error
