"""Exercise the host bindings without a data store or any personal extension."""

from datetime import date
from unittest.mock import patch

import numpy as np
import polars as pl
import pytest
from app.backtest import guards, matrix, optimizer, robust_optimizer
from app.backtest.shared_research import HAS_SHARED_RESEARCH
from app.factors import dsl, py_expr, registry
from app.strategy import custom_signals, scoring
from tivelo_backtest.legacy import optimizer as grid
from tivelo_backtest.legacy import robust_optimizer as robust
from tivelo_backtest.research import matrix_features, matrix_selection


def test_shared_algorithms_keep_host_interfaces():
    from tivelo_backtest.research import catalog, signals
    from tivelo_backtest.research import dsl as parser

    assert optimizer.expand_param_grid is grid.expand_param_grid
    assert guards.validate_primary_objective is grid.validate_primary_objective
    assert robust_optimizer.robust_score is robust.robust_score
    assert dsl.DslError is parser.DslError
    spec = registry.get_factor("strict_broken_limit")
    assert isinstance(spec, catalog.FactorSpec)
    assert (spec.id, spec.kind) == ("strict_broken_limit", "base")
    defaults = {"ma20": 1.0, "rsi": 0.5}
    overrides = {"scoring": {"ma20": 2.0}}
    assert scoring.effective_scoring(defaults, overrides) == {"ma20": 2.0, "rsi": 0.5}
    assert scoring.effective_scoring(defaults, {**overrides, "scoring_replace": True}) == {"ma20": 2.0}
    assert scoring.effective_scoring(defaults, {"scoring_replace": True}) == {}
    assert custom_signals.resolve_column is signals.resolve_column
    assert not py_expr.compile_python_expression("import math").ok
    assert not py_expr.compile_python_expression("ctx.col('close')._private").ok


def test_engine_and_host_share_cache_and_custom_feature_resolution():
    frame = pl.DataFrame(
        {
            "symbol": ["A", "B"],
            "date": [date(2025, 3, 3)] * 2,
            **{name: [8.0, 12.0] for name in ("open", "high", "low", "close", "volume")},
        }
    )
    data = matrix.build_market_data_matrix(frame)
    cache = matrix.MatrixComputeCache(max_bytes=65536)
    with cache.activate(data):
        assert matrix_features.active_matrix_compute_cache() is cache
        avg = matrix.rolling_mean(data.close, 1)
        assert matrix_features.rolling_mean(data.close, 1) is avg
        with patch.object(matrix, "matrix_feature", return_value=data.close) as resolve:
            scores = matrix.build_matrix_score(
                data,
                np.ones(data.shape, dtype=bool),
                {"local": 1.0},
                None,
                True,
                fallback=np.zeros(data.shape),
            )
        resolve.assert_called_once_with(data, "local")
        assert scores.tolist() == [[0.0, 100.0]]
    assert matrix_features.active_matrix_compute_cache() is None
    cache.close()


@pytest.mark.skipif(not HAS_SHARED_RESEARCH, reason="Requires the shared research kernels")
def test_research_delegation_keeps_io_in_the_host():
    from app.backtest import (
        dynamic_daily,
        evidence,
        factor,
        mining_runtime,
        price_basis,
        walkforward,
    )
    from app.backtest import entry_filtering as filters
    from app.backtest import fundamentals as financials
    from app.backtest import guardian as diagnostics
    from app.backtest import mining as search
    from app.backtest import stats_v2 as statistics
    from tivelo_backtest.legacy import daily_prices
    from tivelo_backtest.research import (
        calendar_folds,
        causality,
        entry_filtering,
        factor_metrics,
        fundamentals,
        guardian,
        stats_v2,
    )

    signals = matrix.make_signal_matrix((3, 1), entry=np.ones((3, 1)), exit=np.ones((3, 1)))
    entry_mask = np.array([True, False, True])
    exit_mask = np.array([False, True, False])
    actual = matrix.apply_time_masks(signals, entry_mask, exit_mask)
    expected = matrix_selection.apply_time_masks(signals, entry_mask, exit_mask)
    for key in ("entry", "exit", "score", "entry_signal_code", "exit_signal_code"):
        np.testing.assert_array_equal(getattr(actual, key), getattr(expected, key))
        assert not getattr(actual, key).flags.writeable
    assert dynamic_daily.exact_execution_prices is daily_prices.exact_execution_prices
    assert price_basis.BackwardAdjustment.matrix is daily_prices.BackwardAdjustment.matrix
    assert factor.FactorBacktestService._calc_ic is factor_metrics.FactorMetrics._calc_ic
    assert mining_runtime._factor_metric is factor_metrics._factor_metric
    assert financials.build_fundamental_matrices is fundamentals.build_fundamental_matrices
    assert search.MiningService.__module__ == "app.backtest.mining"
    assert diagnostics.evaluate_check is guardian.evaluate_check
    assert statistics.newey_west_t is stats_v2.newey_west_t
    assert walkforward.generate_folds is calendar_folds.generate_folds
    assert filters.stock_pass is entry_filtering.stock_pass
    assert evidence._perturb_matrix is causality._perturb_matrix
    assert evidence._perturb_frame is causality._perturb_frame
    assert evidence._compare_frames is causality._compare_frames


def test_regime_alignment_uses_previous_trading_label_and_rejects_gaps():
    from app.backtest.regime_alignment import align_regime_t_minus_one
    from tivelo_backtest.research.regime_alignment import (
        align_regime_t_minus_one as shared_align,
    )

    labels = ("2026-01-09", "2026-01-12", "2026-01-13")  # Friday, Monday, Tuesday
    start, end = date(2026, 1, 12), date(2026, 1, 13)
    regimes = {
        "2026-01-09": ("weak", 20),
        "2026-01-11": ("range", 50),
        "2026-01-12": {"state": "strong", "score": 80},
        "2026-01-13": ("weak", 10),
    }
    for align in (align_regime_t_minus_one, shared_align):
        assert align(labels, regimes, start, end) == [None, ("weak", 20.0), ("strong", 80.0)]
        missing_monday = {day: point for day, point in regimes.items() if day != labels[1]}
        with pytest.raises(ValueError, match="缺少前一交易日环境 2026-01-12"):
            align(labels, missing_monday, start, end)


def test_rank_correlation_matches_shared_kernel_with_date_bounds():
    from app.backtest import mining as search
    from tivelo_backtest.research import mining as shared_mining

    start = date(2024, 1, 3)
    end = date(2024, 1, 4)
    panel = pl.DataFrame({
        "date": [date(2024, 1, 2)] * 3 + [start] * 3 + [end] * 3 + [date(2024, 1, 5)] * 3,
        "a": [1.0, 2.0, 3.0] * 4,
        "b": [3.0, 2.0, 1.0, 10.0, 20.0, 30.0, None, 1.0, None, 3.0, 2.0, 1.0],
    })
    actual = search.compute_rank_correlation(panel, ["a", "b"], start, end)
    expected = shared_mining.compute_rank_correlation(panel, ["a", "b"], start, end)

    assert actual.factor_names == expected.factor_names == ("a", "b")
    assert actual.n_dates == expected.n_dates == 2
    assert actual.n_rows == expected.n_rows == 6
    assert actual.pair_counts == expected.pair_counts == ((2, 1), (1, 1))
    np.testing.assert_allclose(actual.matrix, expected.matrix)
    np.testing.assert_allclose(actual.matrix, np.ones((2, 2)))


def test_research_template_reaches_the_shared_engine_via_the_safe_matrix_api():
    from pathlib import Path

    from app.strategy.engine import StrategyEngine
    from tivelo_backtest.legacy.factor_rank import FactorRankResearchMatrixStrategy

    path = Path(matrix.__file__).resolve().parents[1] / "strategy/research/factor_rank_research.py"
    loaded = StrategyEngine._load_file(path)
    assert loaded.meta["research_only"] is True
    assert isinstance(loaded.matrix_strategy, FactorRankResearchMatrixStrategy)
    assert loaded.matrix_strategy.required_fields_for_params({"scoring": {"ma20": 1.0}}) == {"ma20"}
