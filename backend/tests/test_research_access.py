import pytest

from app.services import api_tokens
from app.services.backtest_job_store import BacktestJobError, BacktestJobStore, now
from app.services.research_access import ResearchTasks


def test_separate_subjects_and_credential_rotation(tmp_path):
    store = BacktestJobStore(tmp_path / "jobs")
    api = ResearchTasks(store, tmp_path)
    origin = {"client_ip": "127.0.0.1"}
    a, token_a = api_tokens.issue_research_token(tmp_path, "a", ["read:research", "cancel:research"])
    b, token_b = api_tokens.issue_research_token(tmp_path, "b", ["read:research"])
    jobs = [store.submit_research(subject=r["research_subject"], idempotency_key="same",
                                  plan_fingerprint="fake", config={}) for r in (a, b)]
    job_a, job_b = (job["id"] for job in jobs)
    assert api.history(token_a, **origin)[1] == 1
    assert api.history(token_a, **origin)[0][0]["id"] == job_a
    for action in (api.status, api.result, api.cancel):
        with pytest.raises(BacktestJobError) as hidden:
            action(token_a, job_b, **origin)
        assert hidden.value.code == "NOT_FOUND"
    with pytest.raises(BacktestJobError) as no_scope:
        api.cancel(token_b, job_b, **origin)
    assert no_scope.value.code == "RESEARCH_FORBIDDEN"
    assert store.get(job_b)["state"] == "queued"
    assert store.next_queued(research_enabled=True)["id"] == job_a
    path = store.write_result(job_a, {"result_id": "fixture", "items": [1]})
    with store.transaction(job_a) as row:
        row.update(result_path=path, state="succeeded", finished_at=now())
    assert api.result(token_a, job_a, **origin)["items"] == [1]
    with pytest.raises(BacktestJobError) as network:
        api.history(token_a, client_ip="203.0.113.1")
    assert network.value.code == "RESEARCH_NETWORK_DENIED"
    rotated, new_token = api_tokens.issue_research_token(tmp_path, "rotated", ["read:research"], rotate_token_id=a["id"])
    assert rotated["id"] != a["id"] and rotated["research_subject"] == a["research_subject"]
    with pytest.raises(BacktestJobError) as revoked:
        api.status(token_a, job_a, **origin)
    assert revoked.value.code == "INVALID_CREDENTIAL"
    assert api.result(new_token, job_a, **origin)["items"] == [1]
    _, legacy = api_tokens.create_token(tmp_path, "legacy", ["run:backtest"])
    with pytest.raises(BacktestJobError) as legacy_denied:
        api.history(legacy, **origin)
    assert legacy_denied.value.code == "RESEARCH_FORBIDDEN"


def test_submit_uses_credential_subject_and_fails_closed_without_admission(tmp_path):
    from app.services.research_plan import EvaluationBudget, ResearchPlanAdmission

    store = BacktestJobStore(tmp_path / "jobs")
    origin = {"client_ip": "127.0.0.1"}
    a, token_a = api_tokens.issue_research_token(tmp_path, "a", ["submit:research"])
    _, token_b = api_tokens.issue_research_token(tmp_path, "b", ["submit:research"])
    with pytest.raises(BacktestJobError) as disabled:
        ResearchTasks(store, tmp_path).preflight(token_a, {}, **origin)
    assert disabled.value.code == "RESEARCH_UNAVAILABLE"
    admission = ResearchPlanAdmission(store, lambda _: ({"strategy": "v1"}, EvaluationBudget(1, 1, 0, 0, 0, 1)))
    api = ResearchTasks(store, tmp_path, admission=admission)
    plan_id, _ = api.preflight(token_a, {}, **origin)
    with pytest.raises(BacktestJobError) as hidden:
        api.submit(token_b, plan_id, "key", **origin)
    assert hidden.value.code == "PLAN_NOT_FOUND"
    job = api.submit(token_a, plan_id, "key", **origin)
    assert store.get(job["id"])["config"]["subject"] == a["research_subject"]
    assert store.pending_count() == 1
    assert store.next_queued() is None


def test_rate_limit_is_per_subject_and_survives_rotation(tmp_path, monkeypatch):
    monkeypatch.setenv("OPEN_API_RATE_LIMIT_PER_MIN", "1")
    api = ResearchTasks(BacktestJobStore(tmp_path / "jobs"), tmp_path)
    scopes = ["read:research"]
    origin = {"client_ip": "127.0.0.1"}
    a, token_a = api_tokens.issue_research_token(tmp_path, "a", scopes)
    _, token_b = api_tokens.issue_research_token(tmp_path, "b", scopes)
    assert api.history(token_a, **origin) == ([], 0)
    _, rotated = api_tokens.issue_research_token(tmp_path, "a", scopes, rotate_token_id=a["id"])
    with pytest.raises(BacktestJobError) as limited:
        api.history(rotated, **origin)
    assert limited.value.code == "RESEARCH_RATE_LIMIT"
    assert api.history(token_b, **origin) == ([], 0)
