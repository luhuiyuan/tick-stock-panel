"""策略评估/正式回测的任务摘要应同时带组合口径指标, 且不抬高 CORE 校验门槛。"""
from app.api import backtest_jobs as jobs
from app.backtest.performance_selection import CORE, _metrics


def _stats(**extra):
    stats = {
        "mode": "full",
        "full_kind": "candidate_execution",
        "avg_return": 0.0041,
        "median_return": -0.0397,
        "win_rate": 0.3338,
        "profit_factor": 2.2,
        "n_trades": 3125,
        "n_days": 318,
        "avg_duration": 6.9,
        "total_return": -0.3589,
        "annual_return": -0.297,
        "sharpe": -0.96,
        "max_drawdown": -0.5041,
    }
    stats.update(extra)
    return stats


def test_strategy_assessment_metrics_include_portfolio_summary():
    metrics = jobs._extract_metrics({"stats": _stats()}, strategy_assessment=True)
    for key in CORE:
        assert key in metrics
    assert metrics["total_return"] == -0.3589
    assert metrics["sharpe"] == -0.96
    assert metrics["max_drawdown"] == -0.5041
    assert metrics["research_only"] is True


def test_formal_metrics_include_portfolio_summary():
    metrics = jobs._extract_metrics({"stats": _stats()}, formal=True)
    assert metrics["total_return"] == -0.3589
    assert metrics["sharpe"] == -0.96
    assert metrics["max_drawdown"] == -0.5041


def test_plain_strategy_metrics_use_full_schema():
    # 摘要统一走 metrics_schema：字段集合由字段表派生，不再按路径裁剪。
    metrics = jobs._extract_metrics({"stats": _stats()})
    assert set(metrics) == {
        "total_return", "annual_return", "sharpe", "max_drawdown",
        "win_rate", "profit_factor", "n_trades", "n_days", "avg_duration",
        "avg_return", "median_return",
    }


def test_schema_single_source_for_all_metric_lists():
    from app.backtest.metrics_schema import CORE, FIELDS, SUMMARY_KEYS
    from app.services import backtest_job_store, research_results, research_strategy_baselines

    assert CORE == tuple(f.name for f in FIELDS if f.evaluate)
    assert SUMMARY_KEYS == tuple(f.name for f in FIELDS if f.summarize)
    assert backtest_job_store.STRATEGY_METRIC_KEYS == SUMMARY_KEYS
    assert research_strategy_baselines.METRIC_KEYS == SUMMARY_KEYS
    assert research_results._SUMMARY_STAT_KEYS == SUMMARY_KEYS


def test_plain_strategy_metrics_include_per_trade_summary():
    stats = {
        "total_return": -0.288, "annual_return": -0.3176, "sharpe": -0.6,
        "max_drawdown": -0.4428, "win_rate": 0.343, "n_trades": 2,
        "profit_factor": 1.78, "avg_pnl": -0.0026, "median_pnl": -0.0513,
        "avg_holding_days": 2.0,
    }
    trades = [{"entry_date": "2026-01-06", "exit_date": "2026-01-07"},
              {"entry_date": "2026-01-06", "exit_date": "2026-01-08"},
              {"entry_date": "2026-01-09", "exit_date": "2026-01-12"}]
    metrics = jobs._extract_metrics({"stats": stats, "trades": trades})
    assert metrics["avg_return"] == -0.0026
    assert metrics["median_return"] == -0.0513
    assert metrics["profit_factor"] == 1.78
    assert metrics["avg_duration"] == 2.0
    assert metrics["n_days"] == 2


def test_core_integrity_check_unaffected_by_missing_portfolio_fields():
    report = {"stats": {k: v for k, v in _stats().items()
                        if k not in ("total_return", "annual_return", "sharpe", "max_drawdown")}}
    assert _metrics(report) is not None
