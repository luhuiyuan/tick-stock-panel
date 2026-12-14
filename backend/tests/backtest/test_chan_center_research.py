"""Broader center hypotheses retain observable-time and portfolio constraints."""
from types import SimpleNamespace

import numpy as np
import pytest

from app.backtest.chan_center import CenterBook, CenterFeatures, CenterPolicy
from app.backtest.chan_center_context import CenterContext, build_center_context
from tests.backtest.test_chan_center import features


def market_data(n=90):
    close = np.repeat(np.linspace(10, 14, n)[:, None], 2, axis=1)
    return SimpleNamespace(close=close, open=close - .1, high=close + .2,
                           low=close - .2, volume=np.ones_like(close) * 1000,
                           symbols=("600000.SH", "000001.SZ"), shape=close.shape)


def test_context_is_prefix_stable_and_does_not_bridge_missing_days():
    market = market_data()
    full = build_center_context(market)
    prefix = market_data()
    for name in ("close", "open", "high", "low", "volume"):
        setattr(prefix, name, getattr(prefix, name)[:70])
    prefix.shape = prefix.close.shape
    short = build_center_context(prefix)
    for name, array in vars(full).items():
        np.testing.assert_allclose(array[:70], getattr(short, name), equal_nan=True)
        assert not array.flags.writeable
    market.close[30, 0] = np.nan
    broken = build_center_context(market)
    assert np.isnan(broken.ma20[49, 0])
    assert np.isfinite(broken.ma20[50, 0])
    assert np.isnan(broken.atr14[44, 0])
    assert np.isfinite(broken.atr14[45, 0])


def test_context_requirement_fails_closed():
    values, days = features()
    with pytest.raises(ValueError, match="上下文"):
        CenterBook(CenterFeatures(values, days), policy=CenterPolicy(entry_trend="ma20_rising"))


@pytest.mark.parametrize("params", [dict(entry_trend="typo"), dict(ranking="typo"),
                                   dict(risk_floor_pct=-.01), dict(target_position=2),
                                   dict(trail_activate=.1), dict(risk_fraction=np.nan)])
def test_invalid_experiments_fail_closed(params):
    with pytest.raises(ValueError):
        CenterPolicy(**params)


def context_for(shape):
    arrays = [np.full(shape, value, dtype=np.float32)
              for value in (.2, 10, 10, 9.9, .1, 10, 1)]
    return CenterContext(*arrays, np.full(shape[0], .6, dtype=np.float32))
