from types import SimpleNamespace

import pytest

from app.services.research_strategy_parameters import (
    strategy_parameter_domain,
    validate_parameter_candidate,
    validate_parameter_request,
)
from app.strategy import config


@pytest.fixture
def domain(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "load_override", lambda *_: {"params": {"lookback": 24}})
    strategy = SimpleNamespace(meta={"id": "s", "backtest_exploratory_param": "exploratory", "params": [
        {"id": "lookback", "type": "int", "default": 20, "unit": "bars"},
        {"id": "bounded", "type": "int", "default": 20, "min": 17},
        {"id": "stop", "type": "float", "default": 5, "min": 1, "max": 9, "step": 0.1},
        {"id": "sparse", "type": "int", "default": 1, "options": [1, 4, 9], "min": 1, "max": 5},
        {"id": "bad", "type": "int", "default": 20, "min": 80},
        {"id": "flag", "type": "bool", "default": False},
        {"id": "exploratory", "type": "bool", "default": False, "optimizable": True},
        {"id": "selection", "type": "select", "default": "a", "options": ["a", "b"], "optimizable": True},
    ]})
    return strategy_parameter_domain(tmp_path, strategy)


def test_domain_keeps_authoritative_ranges_discrete_choices_and_units(domain):
    rows = domain["parameters"]
    assert rows["lookback"] == {"id": "lookback", "type": "int", "default": 20, "baseline": 24,
                                "unit": "bars", "optimizable": True, "reason": None, "source": "qd_inferred",
                                "min": 10, "max": 40, "step": 1, "step_source": "qd_inferred",
                                "recommended": {"min": 10, "max": 40}}
    assert (rows["bounded"]["min"], rows["bounded"]["max"]) == (17, 40)
    assert rows["sparse"]["options"] == [1, 4]
    assert rows["stop"]["recommended"]["max"] < rows["stop"]["max"]
    assert rows["flag"]["reason"] == "regime_parameter"
    assert rows["exploratory"]["reason"] == "fixed_by_strategy"
    assert rows["bad"]["optimizable"] is False
    validate_parameter_candidate(domain, {"lookback": 40, "stop": 8.9, "sparse": 4, "selection": "b"})


@pytest.mark.parametrize("candidate", [
    {"lookback": 41}, {"lookback": 30.0}, {"lookback": True}, {"lookback": "30"},
    {"stop": 1.05}, {"stop": float("inf")}, {"bounded": 16}, {"sparse": 3}, {"sparse": 9},
    {"missing": 1}, {"bad": 80}, {"flag": True}, {"exploratory": True}, {"selection": "c"},
])
def test_invalid_candidate_is_refused(domain, candidate):
    with pytest.raises(ValueError):
        validate_parameter_candidate(domain, candidate)


def test_request_rejects_effective_duplicates_and_invalid_search_dimensions(domain):
    validate_parameter_request(domain, {"candidates": [{"lookback": 20}, {"lookback": 40}]})
    validate_parameter_request(domain, {"search_parameters": ["lookback", "selection"]})
    for request in (
        {"candidates": [{"lookback": 24}]},
        {"candidates": [{"stop": 8}, {"stop": 8.0, "lookback": 24}]},
        {"search_parameters": ["lookback", "lookback"]},
        {"search_parameters": ["exploratory"]},
        {"candidates": [{}], "search_parameters": ["lookback"]},
    ):
        with pytest.raises(ValueError):
            validate_parameter_request(domain, request)


def test_registered_strategy_uses_persisted_tsp_baseline(tmp_path):
    from pathlib import Path

    from app.strategy.engine import StrategyEngine

    seeds = Path(__file__).resolve().parents[1] / "app" / "strategy" / "seeds"
    strategy_dir = tmp_path / "strategies"
    strategy_dir.mkdir()
    (strategy_dir / "turtle_channel.py").write_bytes((seeds / "turtle_channel.py").read_bytes())
    strategy = StrategyEngine([strategy_dir]).get("turtle_channel")
    config.save_override(tmp_path, "turtle_channel", {"params": {"n_entry": 15}})
    domain = strategy_parameter_domain(tmp_path, strategy)
    assert domain["parameters"]["n_entry"]["default"] == 10
    assert domain["parameters"]["n_entry"]["baseline"] == 15
    validate_parameter_candidate(domain, {"n_entry": 60, "add_atr": 0.3})


def test_reports_only_selected_inferred_sources():
    from app.services.research_strategy_parameters import inferred_parameter_sources

    domain = {"parameters": {
        "range": {"source": "qd_inferred", "step_source": "declared"},
        "step": {"source": "declared", "step_source": "qd_inferred"},
        "other": {"source": "qd_inferred"},
        "manual": {"source": "declared"},
    }}
    assert inferred_parameter_sources(domain, {"search_parameters": ["manual", "range"]}) == {
        "range": {"source": "qd_inferred", "step_source": "declared"},
    }
    assert inferred_parameter_sources(domain, {"candidates": [{"step": 2}]}) == {
        "step": {"source": "declared", "step_source": "qd_inferred"},
    }
