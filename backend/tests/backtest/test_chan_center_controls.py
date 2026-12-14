"""Confirmed execution controls: price gates, cost-aware risk and independent runs."""

import pytest

from app.backtest.chan_center import CenterPolicy
from app.backtest.engine import MatcherConfig


def config(rule="完整新版", **kw):
    return MatcherConfig(matching="open_t+1", initial_capital=100000,
                         max_positions=2, center_policy=CenterPolicy.for_rule_set(rule), **kw)


def test_rule_sets_keep_each_ablation_independent():
    expected = {"原版": (False, False, False), "仅成交门槛": (True, False, False),
                "仅扩大退出": (False, True, False), "仅风险定仓": (False, False, True),
                "完整新版": (True, True, True)}
    for name, flags in expected.items():
        p = CenterPolicy.for_rule_set(name)
        assert (p.entry_gate, p.extended_exit, p.risk_sizing) == flags
    with pytest.raises(ValueError):
        CenterPolicy.for_rule_set("unknown")
