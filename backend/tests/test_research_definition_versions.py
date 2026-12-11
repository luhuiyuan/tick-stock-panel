from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.factors.registry import FactorSpec, isolated_registry, register_factor
from app.services.performance_catalog import strategy_definition_version
from app.services.research_definition_versions import registered_factor_version


def test_strategy_definition_version_tracks_source_and_overrides(tmp_path):
    source = tmp_path / "s.py"
    source.write_text("META = {'name': 'first'}\nVALUE = 1\n")
    strategy = SimpleNamespace(meta={"id": "s", "name": "first"}, file_path=source,
                               entry_signals=[], exit_signals=[], required_features=[])
    engine = SimpleNamespace(get=lambda _: strategy)
    first = strategy_definition_version(tmp_path, engine, "s")
    source.write_text("META = {'name': 'second'}\nVALUE = 1\n")
    assert strategy_definition_version(tmp_path, engine, "s") == first
    source.write_text("META = {'name': 'second'}\nVALUE = 2\n")
    second = strategy_definition_version(tmp_path, engine, "s")
    assert second != first
    overrides = tmp_path / "user_data" / "strategy_overrides"
    overrides.mkdir(parents=True)
    (overrides / "s.json").write_text('{"params": {"period": 30}}')
    assert strategy_definition_version(tmp_path, engine, "s") != second
    source.unlink()
    with pytest.raises(ValueError, match="无法验证"):
        strategy_definition_version(tmp_path, engine, "s")


def test_factor_definition_version_tracks_nested_changes():
    with isolated_registry():
        child = FactorSpec("uf_test_child", "child", "fixture", "close", kind="custom")
        parent = FactorSpec("cf_test_parent", "parent", "fixture", "组合", kind="composite",
                            components=((child.id, 1.0),))
        register_factor(child)
        register_factor(parent)
        before = registered_factor_version([parent.id])
        register_factor(replace(child, version=2, formula_text="open"))
        assert registered_factor_version([parent.id]) != before
        with pytest.raises(ValueError, match="已登记"):
            registered_factor_version(["missing_research_factor"])


def test_preflight_rechecks_registered_strategy_with_explicit_snapshot(tmp_path, monkeypatch):
    from datetime import date

    from app.services import research_input_resolver
    from app.services.backtest_job_store import BacktestJobError, BacktestJobStore
    from app.services.research_plan import EvaluationBudget, ResearchPlanAdmission

    source = tmp_path / "s.py"
    source.write_text("VALUE = 1\n")
    strategy = SimpleNamespace(meta={"id": "s", "name": "fixture", "params": [
        {"id": "lookback", "type": "int", "default": 20},
    ]}, file_path=source,
                               entry_signals=[], exit_signals=[], required_features=[])
    engine = SimpleNamespace(get=lambda _: strategy)
    snapshot_ref = {"job_id": "a" * 64, "node_id": "prices", "snapshot_id": "b" * 64}

    def open_snapshot(data_dir, **kwargs):
        assert data_dir == tmp_path
        assert kwargs == {"snapshot_ref": snapshot_ref, "start": date(2025, 1, 1),
                          "end": date(2025, 1, 31), "symbols": ["600000"]}
        return SimpleNamespace(ref=SimpleNamespace(snapshot_id=snapshot_ref["snapshot_id"]))

    monkeypatch.setattr(research_input_resolver, "open_research_daily_snapshot", open_snapshot)
    store = BacktestJobStore(tmp_path)
    budget = EvaluationBudget(1, 1, 1, 0, 0, 2)
    resolve = research_input_resolver.make_research_input_resolver(tmp_path, engine, plan_budget=lambda *_: budget,
        resolve_dependencies=lambda _: {"execution_inputs": "fixture:v1"},
    )
    admission = ResearchPlanAdmission(store, resolve)
    request = {
        "snapshot_ref": snapshot_ref, "start": "2025-01-01", "end": "2025-01-31",
        "symbols": ["600000"], "strategy_id": "s", "candidates": [{"lookback": 40}],
    }
    for key in ("subject", "input_versions", "budget", "plan_fingerprint", "parameter_domain"):
        with pytest.raises(ValueError, match="由服务端确定"):
            admission.preflight(subject="agent", request={**request, key: "untrusted"})
    plan_id, plan = admission.preflight(subject="agent", request=request)
    assert plan.snapshot()["input_versions"] == {
        "daily_snapshot": snapshot_ref["snapshot_id"], "strategy": strategy_definition_version(tmp_path, engine, "s"),
        "execution_inputs": "fixture:v1",
    }
    frozen = plan.snapshot()["parameter_domain"]
    assert frozen["parameters"]["lookback"]["max"] == 40
    with pytest.raises(ValueError, match="超出"):
        admission.preflight(subject="agent", request={**request, "candidates": [{"lookback": 41}]})
    from app.services import research_strategy_parameters

    with monkeypatch.context() as patch:
        patch.setattr(research_strategy_parameters, "RULES_VERSION", "different")
        with pytest.raises(BacktestJobError) as drift:
            admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once")
        assert drift.value.code == "PLAN_INPUT_DRIFT"
    source.write_text("VALUE = 2\n")
    with pytest.raises(BacktestJobError) as drift:
        admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once")
    assert drift.value.code == "PLAN_INPUT_DRIFT"
    assert store.pending_count() == 0


def test_independent_factor_evidence_is_required_at_preflight_and_submit(tmp_path, monkeypatch):
    from app.services import research_input_resolver as resolver
    from app.services.backtest_job_store import BacktestJobError, BacktestJobStore
    from app.services.research_plan import EvaluationBudget, ResearchPlanAdmission

    store = BacktestJobStore(tmp_path)
    snapshot = {"job_id": "a" * 64, "node_id": "prices", "snapshot_id": "b" * 64}
    monkeypatch.setattr(resolver, "open_research_daily_snapshot",
                        lambda *_args, **_kwargs: SimpleNamespace(ref=SimpleNamespace(snapshot_id=snapshot["snapshot_id"])))
    with isolated_registry():
        factor = FactorSpec("uf_test_evidence", "child", "fixture", "close", kind="custom")
        register_factor(factor)
        request = {"snapshot_ref": snapshot, "start": "2025-01-01", "end": "2025-01-31",
                   "symbols": ["600000"], "factor_ids": [factor.id]}
        dependencies = {}
        budget_calls = []

        def budget(*_):
            budget_calls.append(True)
            return EvaluationBudget(1, 1, 0, 0, 0, 1)

        resolve = resolver.make_research_input_resolver(tmp_path, None, plan_budget=budget,
                                                        resolve_dependencies=lambda _: dependencies)
        admission = ResearchPlanAdmission(store, resolve)
        with pytest.raises(ValueError):
            admission.preflight(subject="agent", request=request)
        strict = {**request, "factor_mode": "independent_confirmation"}
        for code, add in (
            ("RESEARCH_CALENDAR_UNVERIFIED", {"calendar": "fixture:calendar"}),
            ("RESEARCH_MEMBERSHIP_UNVERIFIED", {"historical_membership": "fixture:universe"}),
            ("RESEARCH_DEPENDENCIES_UNVERIFIED", {"execution_inputs": "fixture:execution"}),
        ):
            with pytest.raises(BacktestJobError) as exc:
                admission.preflight(subject="agent", request=strict)
            assert exc.value.code == code
            dependencies.update(add)
        assert not budget_calls
        plan_id, plan = admission.preflight(subject="agent", request=strict)
        assert plan.snapshot()["input_versions"]["historical_membership"] == "fixture:universe"
        del dependencies["historical_membership"]
        with pytest.raises(BacktestJobError) as drift:
            admission.submit(subject="agent", plan_id=plan_id, idempotency_key="strict")
        assert drift.value.code == "PLAN_INPUT_DRIFT"
        exploratory_id, _ = admission.preflight(subject="agent", request={**request, "factor_mode": "exploration"})
        exploratory_job = admission.submit(subject="agent", plan_id=exploratory_id, idempotency_key="explore")
        assert store.pending_count() == 1
        dependencies["historical_membership"] = "fixture:universe"
        strict_job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="strict")
        assert store.mark_cancel_requested(exploratory_job["id"])
        assert store.next_queued(research_enabled=True)["id"] == strict_job["id"]
        del dependencies["calendar"]

        from app.services.research_execution import execute_claimed_research

        execute_claimed_research(
            store, strict_job["id"], deadline=1, clock=lambda: 0, resolve=resolve,
            run=lambda *_: pytest.fail("evaluation started without verified calendar"),
        )
        assert store.get(strict_job["id"])["error"] == "PLAN_INPUT_DRIFT"
        assert store.read_result(strict_job["id"]) is None
