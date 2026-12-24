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


def test_plain_strategy_metrics_unchanged():
    metrics = jobs._extract_metrics({"stats": _stats()})
    assert set(metrics) == {
        "total_return", "annual_return", "sharpe", "max_drawdown", "n_trades", "win_rate",
    }


def test_core_integrity_check_unaffected_by_missing_portfolio_fields():
    report = {"stats": {k: v for k, v in _stats().items()
                        if k not in ("total_return", "annual_return", "sharpe", "max_drawdown")}}
    assert _metrics(report) is not None
