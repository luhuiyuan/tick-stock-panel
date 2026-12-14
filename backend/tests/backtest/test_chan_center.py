"""Position-dependent rules must use fills, not hypothetical signal positions."""
from datetime import date

import numpy as np
import polars as pl
import pytest

from app.backtest.chan_center import CENTER_DTYPE, CenterBook, CenterFeatures
from app.backtest.engine import BacktestEngine, MatcherConfig
from app.backtest.matrix import (
    build_market_data_matrix,
    build_market_matrix_from_signals,
    make_signal_matrix,
)


def features(days=10, assets=1):
    values = np.zeros((days, assets), dtype=CENTER_DTYPE)
    for field in ("bottom", "top"):
        values[field] = np.nan
    values["valid"] = True
    values["center"] = 1
    values["low"] = 10
    values["high"] = 12
    values["eligible"] = True
    ordinals = np.arange(date(2024, 1, 1).toordinal(), date(2024, 1, 1).toordinal() + days)
    values["bottom_at"] = ordinals[0] - 1
    values["top_at"] = ordinals[0] - 1
    return values, ordinals


def test_freeze_only_on_fill_and_stop_beats_top():
    values, days = features()
    values["bottom"][0, 0] = 10.1
    values["bottom_at"][0, 0] = days[0] - 1
    book = CenterBook(CenterFeatures(values, days))
    buys, _ = book.on_close(0, np.array([10.5]), {})
    assert 0 in buys
    assert book.states[0].frozen is None
    book.on_fill(0, buys[0])
    values["low"][1:, 0] = 9
    values["top"][1, 0] = 11.9
    _, sells = book.on_close(1, np.array([9.8]), {0: {}})
    assert sells[0].reason == "center_stop"
    assert book.states[0].frozen == (10.0, 12.0)


def test_phase_switch_temporal_filter_and_above_center_entry():
    values, days = features()
    book = CenterBook(CenterFeatures(values, days))
    book.on_close(0, np.array([11.0]), {})
    values["high"][1:, 0] = 13
    values["buy_at"][1:4, 0] = [days[0], days[1], days[2]]
    values["buy_code"][1:4, 0] = 3
    assert not book.on_close(1, np.array([14.0]), {})[0]
    assert not book.on_close(2, np.array([14.0]), {})[0]
    buys, _ = book.on_close(3, np.array([14.0]), {})
    assert buys[0].signal_id == "center_bsp_3a_buy"
    book.on_fill(0, buys[0])
    assert book.states[0].frozen == (10.0, 13.0)


def test_reentry_requires_new_endpoint_after_exit_and_sell_wins():
    values, days = features()
    values["bottom"][:] = 10.1
    values["bottom_at"][:] = days[0]
    book = CenterBook(CenterFeatures(values, days))
    buy = book.on_close(1, np.array([10.3]), {})[0][0]
    book.on_fill(0, buy)
    book.on_exit(0, days[2])
    assert not book.on_close(3, np.array([10.3]), {})[0]
    values["bottom_at"][4, 0] = days[3]
    assert book.on_close(4, np.array([10.3]), {})[0]
    values["top"][5, 0] = 11.9
    values["bottom_at"][5, 0] = days[4]
    assert not book.on_close(5, np.array([10.3]), {})[0]


def simulate(values, days, *, patches=None, absent=(), config=None, lesson24=None):
    patches = patches or {}
    rows = []
    for t, ordinal in enumerate(days):
        for a in range(values.shape[1]):
            if (t, a) in absent:
                continue
            rows.append({"symbol": f"60000{a}.SH", "date": date.fromordinal(int(ordinal)),
                         "open": 10.5, "high": 11.0, "low": 10.0, "close": 10.5,
                         "volume": 1000.0, "amount": 1050000.0,
                         "signal_limit_up": False, "signal_limit_down": False,
                         **patches.get((t, a), {})})
    market = build_market_data_matrix(pl.DataFrame(rows))
    entry = np.isfinite(values["bottom"]) | (values["buy_at"] > 0)
    if lesson24 is not None:
        for (day, asset), observation in lesson24.observations.items():
            if observation.divergences:
                entry[np.searchsorted(days, day), asset] = True
    signals = make_signal_matrix(market.shape, entry=entry,
                                 score=np.ones(market.shape),
                                 center_features=CenterFeatures(values, days, lesson24=lesson24))
    matrix = build_market_matrix_from_signals(market, signals, entry_delay_bars=1, exit_delay_bars=1)
    result = BacktestEngine(repo=None).simulate_market_matrix(
        matrix, config or MatcherConfig(matching="open_t+1", initial_capital=100000,
                                       max_positions=1, fees_pct=0, slippage_bps=0))
    return result, matrix


def test_payload_survives_pipeline_slicing_and_masks():
    from app.backtest.matrix import (
        MatrixPipelineConfig,
        MatrixStrategyPipeline,
        apply_time_masks,
        slice_signal_matrix,
    )

    values, days = features(7)
    class Strategy:
        def compute_signals(self, market, params):
            return make_signal_matrix(market.shape, entry=np.ones(market.shape),
                                      center_features=CenterFeatures(values, days))
    rows = [{"symbol": "600000.SH", "date": date.fromordinal(int(d)), "open": 11.0,
             "high": 12.0, "low": 10.0, "close": 11.0, "volume": 100.0} for d in days]
    market = build_market_data_matrix(pl.DataFrame(rows))
    result = MatrixStrategyPipeline().run(Strategy(), market, {}, MatrixPipelineConfig(
        basic_filter={"enabled": False}, scoring={}, order_by="score", descending=True))
    sliced = slice_signal_matrix(result, 2, 5)
    masked = apply_time_masks(sliced, np.array([False, True, True]), np.ones(3, dtype=bool))
    np.testing.assert_array_equal(masked.center_features.days, days[2:5])
    assert masked.entry[:, 0].tolist() == [0, 1, 1]
    assert not masked.center_features.values.flags.writeable


def test_same_center_extension_does_not_switch_phase():
    values, days = features(8)
    book = CenterBook(CenterFeatures(values, days))
    for t in range(8):
        book.on_close(t, np.array([11.0]), {})
    assert book.states[0].phase_since == 0


def test_center_matrix_cannot_bypass_admission():
    values, days = features(6)
    with pytest.raises(ValueError, match="中枢持仓"):
        simulate(values, days)
