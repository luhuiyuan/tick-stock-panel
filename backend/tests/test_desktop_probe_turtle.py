"""Frozen-package preflight: packaged turtle seed must load and match reference."""


def test_turtle_runtime_probe_loads_seed_and_matches_reference():
    from app.desktop_engines.probe import _turtle_runtime_check

    result = _turtle_runtime_check()
    assert result["loaded"] is True
    assert result["matches_reference"] is True
    assert result["warm_ms"] < 1000
