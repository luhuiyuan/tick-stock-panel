"""Exercise the shared queue with an in-test executor; no service or backtest."""
from concurrent.futures import ThreadPoolExecutor

import pytest

from app.services.backtest_job_store import BacktestJobError, BacktestJobStore, now
from app.services.research_plan import EvaluationBudget, FrozenResearchPlan


def submit(store, key, *, subject="agent-a", candidate=20):
    plan = FrozenResearchPlan.freeze(
        request={"lookback": candidate}, input_versions={"strategy": "s:v1"},
        budget=EvaluationBudget(1, 1, 0, 0, 0, 1),
    )
    plan.verify_input_versions({"strategy": "s:v1"})
    return store.submit_research(
        subject=subject, idempotency_key=key, plan_fingerprint=plan.fingerprint,
        config=plan.request(),
    )


def test_concurrent_idempotent_submit_and_conflict(tmp_path):
    store = BacktestJobStore(tmp_path)
    with ThreadPoolExecutor(max_workers=2) as threads:
        jobs = list(threads.map(lambda _: submit(store, "same"), range(2)))
    assert jobs[0]["id"] == jobs[1]["id"]
    with pytest.raises(BacktestJobError) as error:
        submit(store, "same", candidate=30)
    assert error.value.code == "IDEMPOTENCY_CONFLICT"
    assert submit(store, "same", subject="agent-b")["id"] != jobs[0]["id"]
    assert store.pending_count() == 2


def test_research_claim_requires_opt_in_and_archives_result(tmp_path):
    store = BacktestJobStore(tmp_path)
    job = submit(store, "archive")
    assert store.next_queued() is None
    assert store.get(job["id"])["state"] == "queued"
    assert store.next_queued(research_enabled=True)["id"] == job["id"]
    assert store.next_queued(research_enabled=True) is None
    result = {"result_id": "fixture-result", "summary": {"evaluated": 1}}
    path = store.write_result(job["id"], result)
    with store.transaction(job["id"]) as row:
        row.update(state="succeeded", result_path=path, finished_at=now())
    reopened = BacktestJobStore(tmp_path)
    assert reopened.recover_interrupted() == 0
    assert reopened.read_result(job["id"]) == result
    assert submit(reopened, "archive")["state"] == "succeeded"


def test_cancel_and_restart_do_not_resubmit(tmp_path):
    store = BacktestJobStore(tmp_path)
    cancelled = submit(store, "queued-cancel")
    assert store.mark_cancel_requested(cancelled["id"])
    assert store.get(cancelled["id"])["state"] == "cancelled"
    running = submit(store, "running-cancel")
    assert store.next_queued(research_enabled=True)["id"] == running["id"]
    assert store.mark_cancel_requested(running["id"])
    assert store.get(running["id"])["state"] == "cancelling"
    queued = submit(store, "queued-restart")
    reopened = BacktestJobStore(tmp_path)
    assert reopened.recover_interrupted() == 2
    for job in (running, queued):
        assert reopened.get(job["id"])["state"] == "interrupted"
        assert reopened.read_result(job["id"]) is None
    assert reopened.next_queued(research_enabled=True) is None


def test_legacy_routes_do_not_expose_or_mutate_internal_jobs(tmp_path, monkeypatch):
    from fastapi import HTTPException

    from app.api import backtest_jobs

    store = BacktestJobStore(tmp_path)
    job_id = submit(store, "hidden")["id"]
    monkeypatch.setattr(backtest_jobs, "get_store", lambda: store)
    monkeypatch.setattr(backtest_jobs, "admit_request", lambda *_: None)
    assert store.list_page() == ([], 0)
    for operation in (backtest_jobs.get_job, backtest_jobs.get_result,
                      backtest_jobs.cancel_job, backtest_jobs.retry_job, backtest_jobs.delete_job):
        with pytest.raises(HTTPException) as error:
            operation(job_id, None)
        assert error.value.status_code == 404
    assert store.get(job_id)["state"] == "queued"


def test_research_result_pages_are_subject_scoped_and_immutable(tmp_path):
    from app.services.research_results import read_research_result_page

    store = BacktestJobStore(tmp_path)
    job_id = submit(store, "paged")["id"]
    with pytest.raises(BacktestJobError) as hidden:
        read_research_result_page(store, subject="agent-b", job_id=job_id)
    assert hidden.value.code == "NOT_FOUND"
    with pytest.raises(BacktestJobError) as pending:
        read_research_result_page(store, subject="agent-a", job_id=job_id)
    assert pending.value.code == "RESULT_NOT_READY"

    assert store.next_queued(research_enabled=True)["id"] == job_id
    path = store.write_result(job_id, {"result_id": "fixture", "items": [1, 2, 3]})
    with store.transaction(job_id) as row:
        row.update(result_path=path, state="succeeded", finished_at=now())

    store = BacktestJobStore(tmp_path)
    with pytest.raises(BacktestJobError) as hidden:
        read_research_result_page(store, subject="agent-b", job_id=job_id)
    assert hidden.value.code == "NOT_FOUND"
    with pytest.raises(BacktestJobError) as invalid:
        read_research_result_page(store, subject="agent-a", job_id=job_id, limit=101)
    assert invalid.value.code == "INVALID_PAGE"
    first = read_research_result_page(store, subject="agent-a", job_id=job_id, limit=2)
    assert first == {"job_id": job_id, "result_id": "fixture", "items": [1, 2],
                     "total": 3, "next_offset": 2}
    last = read_research_result_page(store, subject="agent-a", job_id=job_id, offset=2, limit=2)
    assert last["items"] == [3] and last["next_offset"] is None
    beyond = read_research_result_page(store, subject="agent-a", job_id=job_id, offset=3)
    assert beyond["items"] == [] and beyond["total"] == 3
    assert store.get(job_id)["state"] == "succeeded"

    store.result_path(job_id).unlink()
    with pytest.raises(BacktestJobError) as missing:
        read_research_result_page(store, subject="agent-a", job_id=job_id)
    assert missing.value.code == "RESULT_UNAVAILABLE"


def test_archive_cleanup_preserves_idempotency_and_does_not_remove_active_research(tmp_path):
    store = BacktestJobStore(tmp_path, max_jobs=1)
    finished = submit(store, "retired")
    active = submit(store, "active")
    assert store.list() == []
    assert store.mark_cancel_requested(finished["id"])
    store.create(request_key="legacy", kind="strategy", config={})
    assert store.cleanup() == 1
    assert store.get(finished["id"]) is None
    assert store.get(active["id"])["state"] == "queued"
    store = BacktestJobStore(tmp_path, max_jobs=1)
    with pytest.raises(BacktestJobError) as expired:
        submit(store, "retired")
    assert expired.value.code == "RESEARCH_TASK_EXPIRED"
    assert submit(store, "retired", subject="agent-b")["state"] == "queued"
