"""Registration, public data gate, and isolation from ordinary screening."""
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.strategy import router
from app.backtest.chan_center import FORMAL_BLOCK_REASON
from app.backtest.engine import CENTER_BACKTEST_BLOCK_REASON, BacktestEngine
from app.backtest.strategy import (
    StrategyBacktestConfig,
    StrategyBacktestService,
    StrategyDependencyResolver,
)
from app.strategy.engine import StrategyDataContext, StrategyEngine
from app.strategy.monitor import chan_strategy_monitor_warning


def test_builtin_detail_api_and_dependency_plan(tmp_path):
    engine = StrategyEngine(strategy_dirs=[Path(__file__).resolve().parents[1] / "app/strategy/seeds"])
    strategy = engine.get("chan_center_range")
    assert strategy.stop_loss is None
    assert strategy.max_hold_days is None
    assert strategy.execution_backend == "matrix_native"
    app = FastAPI()
    app.state.strategy_engine = engine
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.include_router(router)
    with TestClient(app) as client:
        listing = client.get("/api/strategies").json()
        assert any(s["id"] == "chan_center_range" for s in listing["strategies"])
        detail = client.get("/api/strategies/chan_center_range")
        assert detail.status_code == 200
        assert detail.json()["backtest_only"]
        assert detail.json()["execution_available"] is False
        assert "仅支持回测" in detail.json()["execution_unavailable_reason"]
        listed = next(s for s in listing["strategies"] if s["id"] == "chan_center_range")
        assert listed["execution_available"] is False
        assert detail.json()["backtest_block_reason"] == CENTER_BACKTEST_BLOCK_REASON
        assert detail.json()["backtest_exploratory_param"] is None
        assert "历史" in detail.json()["backtest_exploratory_warning"]
        assert detail.json()["params_defaults"]["exploratory"] is False
        assert detail.json()["params_defaults"]["rule_set"] == "完整新版"
        rule_param = next(p for p in detail.json()["params"] if p["id"] == "rule_set")
        assert rule_param["option_details"]["中枢结构实验保守版"]["risk_fraction"] == .005
        assert rule_param["option_details"]["中枢结构实验版"]["risk_sizing"] is True
        assert rule_param["option_details"]["第24课止损实验版"]["risk_fraction"] == .01
    plan = StrategyDependencyResolver().resolve(
        strategy, params={}, basic_filter={"enabled": False}, entry_signals=[],
        exit_signals=[], overrides={}, minute_fill=False, asset_type="stock")
    assert plan.warmup_bars == 1000
    assert "amount" in plan.base_columns
    engine.reload()
    assert engine.get("chan_center_range").meta["backtest_block_reason"] == FORMAL_BLOCK_REASON


def test_formal_backtest_and_optimizer_fail_before_loading_current_universe():
    engine = StrategyEngine(strategy_dirs=[Path(__file__).resolve().parents[1] / "app/strategy/seeds"])
    service = StrategyBacktestService(BacktestEngine(repo=None), engine)
    config = StrategyBacktestConfig("chan_center_range", None, date(2024, 1, 1), date(2024, 12, 31))
    result = service.run(config)
    assert result.error == CENTER_BACKTEST_BLOCK_REASON
    assert result.stats == {}
    assert result.trades == []
    assert result.equity_curve == []
    with pytest.raises(ValueError, match="中枢持仓"):
        service.prepare_matrix_optimization([config])


def test_backtest_only_does_not_widen_live_history_or_accept_screen_runs(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api import screener as screener_api
    from app.api.strategy import router as strategy_router
    from app.config import settings
    from app.services.screener import ScreenerService

    seeds = Path(__file__).resolve().parents[1] / "app/strategy/seeds"
    engine = StrategyEngine(strategy_dirs=[seeds])
    baseline = engine.required_history_bars(["macd_golden"])
    assert engine.required_history_bars(["chan_center_range"]) == 1
    assert engine.required_history_bars(["macd_golden", "chan_center_range"]) == baseline
    assert baseline < 1000
    context = StrategyDataContext(
        asset_type="stock", timeframe="1d", as_of=date(2024, 1, 2),
        current=pl.DataFrame({"symbol": ["600000.SH"], "date": [date(2024, 1, 2)], "close": [10.0]}),
    )
    assert engine.prepare_realtime_matrix(context, ["chan_center_range"]) is None

    seen: dict[str, list[str]] = {}

    def fake_build(self, engine, as_of, strategy_ids, **kwargs):
        seen["ids"] = list(strategy_ids)
        return SimpleNamespace()

    def fake_run_all(*args, **kwargs):
        return {}

    monkeypatch.setattr(ScreenerService, "build_strategy_context", fake_build)
    monkeypatch.setattr(settings, "strategy_run_all_first_return_s", 0)
    engine.run_all = fake_run_all
    app = FastAPI()
    app.state.strategy_engine = engine
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.include_router(strategy_router)
    app.include_router(screener_api.router)
    with TestClient(app) as client:
        presets = client.get("/api/screener/strategies").json()["presets"]
        preset = next(item for item in presets if item["id"] == "chan_center_range")
        assert preset["execution_available"] is False
        assert "仅支持回测" in preset["execution_unavailable_reason"]
        single = client.post("/api/strategies/run", json={"strategy_id": "chan_center_range"})
        assert single.status_code == 400
        assert "仅支持回测" in single.json()["detail"]
        preset_run = client.post("/api/screener/run_preset", json={"strategy_id": "chan_center_range"})
        assert preset_run.status_code == 400
        assert "ids" not in seen
        only = client.post("/api/screener/run_all", json={
            "strategy_ids": ["chan_center_range"], "as_of": "2024-01-02", "summary_only": True,
        })
        assert only.status_code == 400
        assert "ids" not in seen
        mixed = client.post("/api/screener/run_all", json={
            "strategy_ids": ["chan_center_range", "macd_golden"],
            "as_of": "2024-01-02",
            "summary_only": True,
        })
        assert mixed.status_code == 200
        assert seen["ids"] == ["macd_golden"]


def test_cannot_run_as_live_screen_or_monitor():
    engine = StrategyEngine(strategy_dirs=[Path(__file__).resolve().parents[1] / "app/strategy/seeds"])
    context = StrategyDataContext(asset_type="stock", timeframe="1d", as_of=date(2024, 1, 1),
                                  current=pl.DataFrame({"symbol": ["600000.SH"]}))
    with pytest.raises(ValueError, match="仅支持回测"):
        engine.run("chan_center_range", context)
    with pytest.raises(ValueError, match="仅支持回测"):
        engine.run_all(context, strategy_ids=["chan_center_range"])
    assert "仅支持回测" in chan_strategy_monitor_warning(engine.get("chan_center_range"))


@pytest.mark.parametrize("price_basis", ["qfq", "dynamic", "hfq"])
@pytest.mark.parametrize("exploratory", [False, True])
def test_center_rejected_before_data_access(price_basis, exploratory):
    engine = StrategyEngine(strategy_dirs=[Path(__file__).resolve().parents[1] / "app/strategy/seeds"])
    service = StrategyBacktestService(BacktestEngine(repo=None), engine)
    config = StrategyBacktestConfig(
        "chan_center_range", None, date(2024, 1, 1), date(2024, 12, 31),
        price_basis=price_basis, params={"exploratory": exploratory},
    )
    assert service.run_with_evidence(config).error == CENTER_BACKTEST_BLOCK_REASON


@pytest.mark.parametrize("price_basis", ["qfq", "dynamic", "hfq"])
def test_overnight_exit_rejected_before_data_access(price_basis):
    engine = StrategyEngine(strategy_dirs=[Path(__file__).resolve().parents[1] / "app/strategy/seeds"])
    service = StrategyBacktestService(BacktestEngine(repo=None), engine)
    result = service.run(StrategyBacktestConfig(
        "overnight_tail_hold", None, date(2024, 1, 1), date(2024, 12, 31), price_basis=price_basis,
    ))
    assert "不支持隔夜分钟卖出" in result.error
    assert not result.trades
