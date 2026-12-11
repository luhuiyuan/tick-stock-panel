import pytest

from app.services.backtest_job_store import BacktestJobError, BacktestJobStore
from app.services.research_execution import ResearchExecution
from app.services.research_plan import (
    EvaluationBudget,
    ResearchPlanAdmission,
    ResolvedResearchInputs,
)


@pytest.fixture
def running_job(tmp_path):
    store = BacktestJobStore(tmp_path)
    budget = EvaluationBudget(1, 1, 1, 0, 0, 8)
    admission = ResearchPlanAdmission(store, lambda _: ResolvedResearchInputs(
        {"strategy": "v1"}, budget, {"rules_version": "v1", "parameters": {}}, {"lag": 1},
    ))
    plan_id, _ = admission.preflight(subject="agent", request={})
    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once")
    assert store.next_queued(research_enabled=True)["id"] == job["id"]
    return store, job["id"]


def test_failed_evaluation_is_charged_and_budget_survives_new_guard(running_job):
    store, job_id = running_job
    guard = ResearchExecution(store, job_id, deadline=10, clock=lambda: 0)

    def fail():
        raise RuntimeError("evaluator failed")

    with pytest.raises(RuntimeError, match="evaluator failed"):
        guard.evaluate(fail)
    assert guard.evaluate(lambda: 42) == 42
    guard = ResearchExecution(store, job_id, deadline=10, clock=lambda: 0)
    with pytest.raises(BacktestJobError) as error:
        guard.evaluate(lambda: pytest.fail("evaluation ran past budget"))
    assert error.value.code == "RESEARCH_BUDGET"
    assert store.get(job_id)["metrics"]["evaluation_calls"] == 2


def test_deadline_and_cancellation_stop_new_evaluation(running_job):
    store, job_id = running_job
    time = [0]
    guard = ResearchExecution(store, job_id, deadline=10, clock=lambda: time[0])
    assert guard.evaluate(lambda: 1) == 1
    time[0] = 10
    with pytest.raises(BacktestJobError) as deadline:
        guard.evaluate(lambda: pytest.fail("evaluation ran at deadline"))
    assert deadline.value.code == "RESEARCH_DEADLINE"
    assert store.mark_cancel_requested(job_id)
    with pytest.raises(BacktestJobError) as cancellation:
        guard.evaluate(lambda: pytest.fail("evaluation ran after cancellation"))
    assert cancellation.value.code == "RESEARCH_CANCELLED"
    assert store.get(job_id)["metrics"]["evaluation_calls"] == 1


@pytest.mark.parametrize("outcome", ["success", "drift", "domain_drift", "payload_drift", "cancel", "deadline"])
def test_claimed_execution_only_publishes_success(running_job, outcome):
    from app.services.research_execution import execute_claimed_research

    store, job_id = running_job
    current = [0]
    invoked = []

    def resolve(_):
        return ResolvedResearchInputs(
            {"strategy": "v2" if outcome == "drift" else "v1"}, EvaluationBudget(1, 1, 1, 0, 0, 8),
            {"rules_version": "v2" if outcome == "domain_drift" else "v1", "parameters": {}},
            {"lag": 2 if outcome == "payload_drift" else 1},
        )

    def run(_plan, guard):
        invoked.append(True)
        value = guard.evaluate(lambda: {"score": 3})
        if outcome == "cancel":
            assert store.mark_cancel_requested(job_id)
        if outcome == "deadline":
            current[0] = 10
        return [value]

    execute_claimed_research(store, job_id, deadline=10, resolve=resolve, run=run, clock=lambda: current[0])
    job = store.get(job_id)
    if outcome == "success":
        assert job["state"] == "succeeded"
        assert store.read_result(job_id)["items"] == [{"score": 3}]
    else:
        assert job["state"] == ("cancelled" if outcome == "cancel" else "failed")
        assert job["error"] == {"drift": "PLAN_INPUT_DRIFT", "domain_drift": "PLAN_INPUT_DRIFT",
                                "payload_drift": "PLAN_INPUT_DRIFT", "cancel": "RESEARCH_CANCELLED",
                                "deadline": "RESEARCH_DEADLINE"}[outcome]
        assert store.read_result(job_id) is None
        assert not store.result_path(job_id).exists()
    assert bool(invoked) == (outcome not in {"drift", "domain_drift", "payload_drift"})


def test_shared_owner_dispatches_research_only_with_runner(tmp_path, monkeypatch):
    from threading import Event

    from app.api import backtest_jobs
    from app.services.research_execution import execute_claimed_research

    store = BacktestJobStore(tmp_path)
    budget = EvaluationBudget(1, 1, 0, 0, 0, 1)
    resolve = lambda _: ({"strategy": "v1"}, budget)  # noqa: E731
    admission = ResearchPlanAdmission(store, resolve)
    plan_id, _ = admission.preflight(subject="agent", request={})
    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once")
    stop = Event()
    monkeypatch.setattr(backtest_jobs, "_stop_event", stop)
    monkeypatch.setattr(backtest_jobs, "get_store", lambda: store)
    legacy = store.create(request_key="legacy", kind="strategy", config={})

    def run_legacy(row, _store):
        assert row["id"] == legacy["id"]
        stop.set()

    monkeypatch.setattr(backtest_jobs, "_run_job", run_legacy)
    backtest_jobs._owner_loop()
    assert store.get(job["id"])["state"] == "queued"
    stop.clear()

    def run_research(row, owner_store):
        assert row["id"] == job["id"]
        execute_claimed_research(owner_store, row["id"], deadline=1, clock=lambda: 0,
                                 resolve=resolve, run=lambda _, guard: [guard.evaluate(lambda: 42)])
        stop.set()

    backtest_jobs._owner_loop(research_runner=run_research)
    assert store.read_result(job["id"])["items"] == [42]


@pytest.mark.parametrize('stop', ['RESEARCH_CANCELLED', 'RESEARCH_DEADLINE', 'RESEARCH_BUDGET'])
def test_interrupted_cost_stress_exposes_missing_stages_but_no_report(tmp_path, stop):
    from app.services.research_access import ResearchTasks
    from app.services.research_execution import execute_claimed_research
    from app.services.research_strategy_windows import MULTIPLIERS

    store = BacktestJobStore(tmp_path)
    budget = EvaluationBudget(1, 1, 0, 0, 0, 1)

    def resolve(_):
        return {"strategy": "v1"}, budget

    admission = ResearchPlanAdmission(store, resolve)
    plan_id, _ = admission.preflight(subject='agent', request={})
    job_id = admission.submit(subject='agent', plan_id=plan_id, idempotency_key='stress')['id']
    assert store.next_queued(research_enabled=True)['id'] == job_id
    clock = [0]

    def run(_, guard):
        stages = [dict(multiplier=m, status='insufficient', reason='NOT_RUN') for m in MULTIPLIERS]
        guard.evaluate(lambda: True)
        stages[0].update(status='complete', reason=None)
        guard.note_diagnostics(stages)
        if stop == 'RESEARCH_CANCELLED':
            assert store.mark_cancel_requested(job_id)
        elif stop == 'RESEARCH_DEADLINE':
            clock[0] = 1
        guard.evaluate(lambda: pytest.fail('called evaluator after stop'))
        pytest.fail('published partial result')

    execute_claimed_research(store, job_id, deadline=1, resolve=resolve, run=run, clock=lambda: clock[0])
    status = ResearchTasks._status(store.get(job_id))
    assert status['evaluation_calls'] == 1 and status['stop_reason'] == stop
    complete, *missing = status['stress_coverage']
    assert complete == {'multiplier': 1., 'status': 'complete', 'reason': None}
    assert [stage['reason'] for stage in missing] == [stop] * 3
    assert not store.result_path(job_id).exists()
