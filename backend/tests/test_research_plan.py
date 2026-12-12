import pytest

from app.services.research_plan import EvaluationBudget, FrozenResearchPlan


def test_budget_includes_baseline_final_and_remaining_pressure_runs():
    assert EvaluationBudget(8, 1, 1, 2, 3, 14).total_calls == 14
    with pytest.raises(ValueError, match="exceeds"):
        EvaluationBudget(8, 1, 1, 2, 3, 13)


@pytest.mark.parametrize("invalid", [-1, 1.5, True])
def test_invalid_budget(invalid):
    with pytest.raises(ValueError, match="integers"):
        EvaluationBudget(8, 1, 1, 2, invalid, 14)


def test_freeze_is_canonical_immutable_and_rejects_drift():
    budget = EvaluationBudget(1, 1, 0, 0, 0, 1)
    request = {"params": {"lookback": 20}, "mode": "full"}
    versions = {"strategy": "s:v1", "prices": "snapshot:1"}
    plan = FrozenResearchPlan.freeze(request=request, input_versions=versions, budget=budget)
    other = FrozenResearchPlan.freeze(
        request=dict(reversed(tuple(request.items()))),
        input_versions=dict(reversed(tuple(versions.items()))), budget=budget,
    )
    assert plan.fingerprint == other.fingerprint
    request["params"]["lookback"] = 30
    plan.request()["params"]["lookback"] = 40
    assert plan.request()["params"]["lookback"] == 20
    plan.verify_input_versions(versions)
    with pytest.raises(ValueError, match="missing or have changed"):
        plan.verify_input_versions({"strategy": "s:v1"})
    versions["prices"] = "snapshot:2"
    with pytest.raises(ValueError, match="missing or have changed"):
        plan.verify_input_versions(versions)
    assert FrozenResearchPlan.freeze(request=request, input_versions=versions, budget=budget).fingerprint != plan.fingerprint


def test_persisted_plan_drift_replay_and_subject(tmp_path):
    from app.services.backtest_job_store import BacktestJobError, BacktestJobStore
    from app.services.research_plan import ResearchPlanAdmission

    versions = {"strategy": "registered:v1"}
    calls = []

    def resolve(request):
        calls.append(request)
        return versions, EvaluationBudget(1, 1, 1, 0, 0, 2)

    store = BacktestJobStore(tmp_path)
    admission = ResearchPlanAdmission(store, resolve)
    request = {"strategy_id": "registered"}
    plan_id, plan = admission.preflight(subject="a", request=request)
    assert plan_id != plan.fingerprint
    assert store.pending_count() == 0
    admission = ResearchPlanAdmission(BacktestJobStore(tmp_path), resolve)
    with pytest.raises(BacktestJobError) as other_subject:
        admission.submit(subject="b", plan_id=plan_id, idempotency_key="key")
    assert other_subject.value.code == "PLAN_NOT_FOUND"
    assert calls == [request]

    versions["strategy"] = "registered:v2"
    with pytest.raises(BacktestJobError) as drift:
        admission.submit(subject="a", plan_id=plan_id, idempotency_key="key")
    assert drift.value.code == "PLAN_INPUT_DRIFT"
    assert store.pending_count() == 0

    versions["strategy"] = "registered:v1"
    job = admission.submit(subject="a", plan_id=plan_id, idempotency_key="key")
    assert job["config"]["request"]["input_versions"] == versions
    assert store.pending_count() == 1
    versions.clear()
    call_count = len(calls)
    assert admission.submit(subject="a", plan_id=plan_id, idempotency_key="key")["id"] == job["id"]
    with pytest.raises(BacktestJobError) as conflict:
        admission.submit(subject="a", plan_id="another", idempotency_key="key")
    assert conflict.value.code == "IDEMPOTENCY_CONFLICT"
    assert len(calls) == call_count


def test_expired_submit_replay_does_not_resolve_again(tmp_path):
    from app.services.backtest_job_store import BacktestJobError, BacktestJobStore
    from app.services.research_plan import ResearchPlanAdmission

    store = BacktestJobStore(tmp_path, max_jobs=1)
    calls = []

    def resolve(request):
        calls.append(request)
        return {"strategy": "v1"}, EvaluationBudget(1, 1, 0, 0, 0, 1)

    admission = ResearchPlanAdmission(store, resolve)
    plan_id, _ = admission.preflight(subject="agent", request={"strategy_id": "s"})
    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once")
    assert store.mark_cancel_requested(job["id"])
    store.create(request_key="legacy", kind="strategy", config={})
    assert store.cleanup() == 1
    before = len(calls)
    with pytest.raises(BacktestJobError) as error:
        admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once")
    assert error.value.code == "RESEARCH_TASK_EXPIRED"
    assert len(calls) == before
    assert store.pending_count() == 1


def test_execution_payload_is_private_persisted_and_checked(tmp_path):
    from app.services.backtest_job_store import BacktestJobError, BacktestJobStore
    from app.services.research_plan import ResearchPlanAdmission, ResolvedResearchInputs

    payload = {"settings": {"lag": 1}}
    budget = EvaluationBudget(1, 1, 0, 0, 0, 1)
    versions = {"execution_inputs": "same-ref"}
    store = BacktestJobStore(tmp_path)
    admission = ResearchPlanAdmission(store, lambda _: ResolvedResearchInputs(versions, budget, None, payload))
    plan_id, plan = admission.preflight(subject="a", request={})
    assert "execution_payload" not in plan.snapshot()
    restored = FrozenResearchPlan.restore(BacktestJobStore(tmp_path).get_research_plan("a", plan_id))
    assert restored.fingerprint == plan.fingerprint
    assert restored.execution_payload() == payload
    restored.execution_payload()["settings"]["lag"] = 9
    assert restored.execution_payload() == {"settings": {"lag": 1}}
    payload["settings"]["lag"] = 2
    assert FrozenResearchPlan.freeze(request={}, input_versions=versions, budget=budget,
                                     execution_payload=payload).fingerprint != plan.fingerprint
    with pytest.raises(BacktestJobError) as exc:
        admission.submit(subject="a", plan_id=plan_id, idempotency_key="once")
    assert exc.value.code == "PLAN_INPUT_DRIFT"
    assert store.pending_count() == 0
    payload["settings"]["lag"] = 1
    job = admission.submit(subject="a", plan_id=plan_id, idempotency_key="once")
    assert FrozenResearchPlan.restore(job["config"]["request"]).execution_payload() == payload


def test_input_gate_charges_preflight_and_new_submit_but_not_replay(tmp_path, monkeypatch):
    from app.services import research_plan
    from app.services.backtest_job_store import BacktestJobError, BacktestJobStore

    now = 0.0
    monkeypatch.setattr(research_plan, "monotonic", lambda: now)
    gate = research_plan.ResearchInputGate(per_subject=2, total=3)
    calls = []

    def resolve(request):
        calls.append(request)
        return {"data": "v1"}, EvaluationBudget(1, 1, 0, 0, 0, 1)

    admission = research_plan.ResearchPlanAdmission(BacktestJobStore(tmp_path), resolve, input_gate=gate.acquire)
    plan_id, _ = admission.preflight(subject="agent", request={})
    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once")
    with pytest.raises(BacktestJobError) as blocked:
        admission.submit(subject="agent", plan_id=plan_id, idempotency_key="new")
    assert blocked.value.code == "RESEARCH_INPUT_RATE_LIMIT"
    assert admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once")["id"] == job["id"]
    admission.preflight(subject="panel", request={})
    with pytest.raises(BacktestJobError) as blocked:
        admission.preflight(subject="other", request={})
    assert blocked.value.code == "RESEARCH_INPUT_RATE_LIMIT" and len(calls) == 3
    now = 60.0
    admission.preflight(subject="other", request={})
    assert len(calls) == 4


def test_input_gate_releases_after_failure_without_charging_busy_request():
    from app.services.backtest_job_store import BacktestJobError
    from app.services.research_plan import ResearchInputGate

    gate = ResearchInputGate(per_subject=1)
    with pytest.raises(ValueError, match="failed input"), gate.acquire("agent"):
        with pytest.raises(BacktestJobError) as busy, gate.acquire("panel"):
            pytest.fail("concurrent resolution was admitted")
        assert busy.value.code == "RESEARCH_ADMISSION_BUSY"
        raise ValueError("failed input")
    with gate.acquire("panel"):
        pass
    with pytest.raises(BacktestJobError) as blocked, gate.acquire("agent"):
        pytest.fail("failed resolution was not charged")
    assert blocked.value.code == "RESEARCH_INPUT_RATE_LIMIT"
