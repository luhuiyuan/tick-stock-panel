from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.research_tasks import make_research_router
from app.services.api_tokens import issue_research_token, revoke_token
from app.services.backtest_job_store import BacktestJobStore, now
from app.services.research_access import ResearchTasks
from app.services.research_plan import EvaluationBudget, ResearchPlanAdmission


def test_local_research_contract(tmp_path):
    store = BacktestJobStore(tmp_path / "jobs")
    budget = EvaluationBudget(1, 1, 1, 0, 0, 3)
    admission = ResearchPlanAdmission(store, lambda _: ({"strategy": "v1"}, budget))
    app = FastAPI()
    app.include_router(make_research_router(ResearchTasks(store, tmp_path, admission=admission),
                                           lambda request: request.client.host if request.client else None))
    scopes = ["read:research", "submit:research", "cancel:research"]
    _, token_a = issue_research_token(tmp_path, "a", scopes)
    record_b, token_b = issue_research_token(tmp_path, "b", scopes)
    prefix = "/api/research/v1"
    with TestClient(app, client=("127.0.0.1", 32123), headers={"Authorization": f"Bearer {token_a}"}) as a, \
         TestClient(app, client=("127.0.0.1", 32124), headers={"Authorization": f"Bearer {token_b}"}) as b:
        assert a.get(f"{prefix}/capabilities").json()["version"] == 1
        frozen = a.post(f"{prefix}/preflight", json={"strategy_id": "s"}).json()
        assert frozen["evaluation_calls"] == 2 and store.pending_count() == 0
        body = {"plan_id": frozen["plan_id"], "idempotency_key": "once"}
        assert b.post(f"{prefix}/tasks", json=body).status_code == 404
        assert a.post(f"{prefix}/tasks", json={**body, "subject": "b"}).status_code == 422
        response = a.post(f"{prefix}/tasks", json=body)
        assert response.status_code == 202
        job_id = response.json()["id"]
        assert a.post(f"{prefix}/tasks", json=body).json()["id"] == job_id
        path = f"{prefix}/tasks/{job_id}"
        assert b.get(f"{prefix}/tasks").json() == {"items": [], "total": 0}
        assert b.get(path).status_code == 404
        assert b.post(f"{path}/cancel").status_code == 404
        assert b.get(f"{path}/result").status_code == 404
        assert a.get(f"{path}/result").status_code == 409
        assert store.next_queued(research_enabled=True)["id"] == job_id
        result_path = store.write_result(job_id, {"result_id": "test", "items": [1, 2]})
        with store.transaction(job_id) as row:
            row.update(state="succeeded", result_path=result_path, finished_at=now())
        assert a.get(f"{path}/result?offset=1&limit=1").json()["items"] == [2]
        assert a.get(f"{path}/result?limit=101").status_code == 422
        assert revoke_token(tmp_path, record_b["id"])
        assert b.get(path).status_code == 401
    with TestClient(app, client=("203.0.113.4", 32123)) as remote:
        response = remote.get(f"{prefix}/capabilities", headers={"Authorization": f"Bearer {token_a}"})
        assert response.status_code == 403


def test_panel_session_scope_and_atomic_cancel_audit(tmp_path):
    from app.api.research_tasks import make_panel_research_router

    store = BacktestJobStore(tmp_path / "jobs")
    jobs = [store.submit_research(subject=subject, idempotency_key="once", plan_fingerprint="fixture", config={})
            for subject in ("a", "b")]
    allow_cancel = [False]
    app = FastAPI()
    app.include_router(make_panel_research_router(
        store, valid_session=lambda req: req.cookies.get("session") == "fixture-session",
        allow_cancel=lambda _: allow_cancel[0],
    ))
    prefix = "/api/panel/research/v1/tasks"
    with TestClient(app) as client:
        assert client.get(prefix).status_code == 401
        client.cookies.set("session", "fixture-session")
        assert client.get(prefix, headers={"Authorization": "Bearer tsp_fixture"}).status_code == 401
        assert {item["id"] for item in client.get(prefix).json()["items"]} == {j["id"] for j in jobs}
        job_id = jobs[0]["id"]
        path = f"{prefix}/{job_id}/cancel"
        assert client.post(path).status_code == 403
        assert store.get(job_id)["state"] == "queued"
        allow_cancel[0] = True
        assert client.post(path).json() == {"accepted": True}
        assert client.post(path).json() == {"accepted": False}
        assert store.get(job_id)["state"] == "cancelled"
        assert store.get(job_id)["config"]["subject"] == "a"
    with store.connection() as conn:
        assert conn.execute("SELECT job_id, actor, subject FROM research_cancel_audit").fetchall() == [
            (job_id, "panel-admin", "a")
        ]


def test_stop_reason_is_stable_and_does_not_expose_adapter_error(tmp_path):
    store = BacktestJobStore(tmp_path)
    owner, token = issue_research_token(tmp_path, "a", ["read:research"])
    job = store.submit_research(subject=owner["research_subject"], idempotency_key="once",
                                plan_fingerprint="fixture", config={})
    app = FastAPI()
    app.include_router(make_research_router(ResearchTasks(store, tmp_path), lambda _: "127.0.0.1"))
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        endpoint = f"/api/research/v1/tasks/{job['id']}"
        assert client.get(endpoint).json()["stop_reason"] is None
        with store.transaction(job["id"]) as row:
            row.update(state="failed", error="PLAN_INPUT_DRIFT", metrics={"evaluation_calls": 1})
        assert client.get(endpoint).json()["stop_reason"] == "PLAN_INPUT_DRIFT"
        with store.transaction(job["id"]) as row:
            row["error"] = "internal /hidden/path"
        result = client.get(endpoint)
        assert result.json()["stop_reason"] == "RESEARCH_EXECUTION_FAILED"
        assert result.json()["evaluation_calls"] == 1
        assert "hidden" not in result.text


def test_discovery_matches_preflight_and_does_not_enqueue(tmp_path, monkeypatch):
    from pathlib import Path
    from types import SimpleNamespace

    from app.services import research_input_resolver
    from app.services.research_strategy_parameters import describe_strategy_parameters
    from app.strategy.config import save_override
    from app.strategy.engine import StrategyEngine

    seeds = Path(__file__).resolve().parents[1] / "app" / "strategy" / "seeds"
    strategies = tmp_path / "strategies"
    strategies.mkdir()
    (strategies / "turtle_channel.py").write_bytes((seeds / "turtle_channel.py").read_bytes())
    engine = StrategyEngine([strategies])
    scope = {"snapshot_id": "b" * 64, "job_id": "a" * 64, "node_id": "prices"}
    monkeypatch.setattr(research_input_resolver, "open_research_daily_snapshot",
                        lambda *_args, **_kwargs: SimpleNamespace(ref=SimpleNamespace(**scope)))
    store = BacktestJobStore(tmp_path)
    resolver = research_input_resolver.make_research_input_resolver(
        tmp_path, engine, plan_budget=lambda *_: EvaluationBudget(1, 1, 1, 0, 0, 2),
        resolve_dependencies=lambda _: {"execution_inputs": "fixture:v1"},
    )
    tasks = ResearchTasks(store, tmp_path, admission=ResearchPlanAdmission(store, resolver),
                          describe_strategy=lambda key: describe_strategy_parameters(tmp_path, engine, key))
    app = FastAPI()
    app.include_router(make_research_router(tasks, lambda _: "127.0.0.1"))
    _, token_read = issue_research_token(tmp_path, "reader", ["read:research"])
    _, token_submit = issue_research_token(tmp_path, "submitter", ["read:research", "submit:research"])
    with TestClient(app) as client:
        prefix = "/api/research/v1"
        endpoint = f"{prefix}/strategies/turtle_channel/parameters"
        client.headers["Authorization"] = f"Bearer {token_read}"
        caps = client.get(f"{prefix}/capabilities").json()
        assert caps["scopes"] == ["read:research"]
        assert caps["operations"]["strategy_parameters"] is True
        assert caps["submission_enabled"] is False
        assert caps["operations"]["cancel"] is False
        assert caps["execution_advertised"] is False
        assert caps["transports"] == {"local_http": True, "research_stdio": False, "public_mcp": False}
        discovery = client.get(endpoint).json()
        assert discovery["parameter_domain"]["parameters"]["n_entry"]["max"] == 60
        body = {"snapshot_ref": scope, "start": "2025-01-01", "end": "2025-01-03",
                "symbols": ["600000.SH"], "strategy_id": "turtle_channel", "candidates": [{"n_entry": 60}]}
        assert client.post(f"{prefix}/preflight", json=body).status_code == 403
        client.headers["Authorization"] = f"Bearer {token_submit}"
        assert client.get(f"{prefix}/capabilities").json()["submission_enabled"] is True
        body["expected_strategy_version"] = discovery["strategy_version"]
        preflight = client.post(f"{prefix}/preflight", json=body)
        assert preflight.status_code == 200, preflight.text
        plan = preflight.json()
        assert plan["parameter_domain"] == discovery["parameter_domain"]
        assert plan["input_versions"]["strategy"] == discovery["strategy_version"]
        assert plan["evaluation_calls"] == plan["budget"]["limit"] == 2
        save_override(tmp_path, "turtle_channel", {"params": {"n_entry": 19}})
        conflict = client.post(f"{prefix}/preflight", json=body)
        assert conflict.status_code == 409
        assert conflict.json()["detail"]["code"] == "PLAN_INPUT_DRIFT"
        refreshed = client.get(endpoint).json()
        assert refreshed["strategy_version"] != discovery["strategy_version"]
        assert refreshed["parameter_domain"]["parameters"]["n_entry"]["baseline"] == 19
        response = client.get(f"{prefix}/strategies/missing/parameters")
        assert response.status_code == 422
        assert response.json()["detail"]["code"] == "INVALID_RESEARCH_REQUEST"
        assert response.json()["detail"]["message"]
    assert store.pending_count() == 0


def test_panel_freezes_writes_and_uses_same_archive_as_external(tmp_path):
    from app.api.auth import is_cross_origin_request
    from app.api.research_tasks import make_panel_research_router
    from app.services.backtest_job_store import PANEL_RESEARCH_SUBJECT

    store = BacktestJobStore(tmp_path)
    version = ['v1']
    enabled = [False]
    admission = ResearchPlanAdmission(store, lambda _: ({'execution_inputs': version[0]}, EvaluationBudget(1, 1, 0, 0, 0, 1)))
    app = FastAPI()
    def cookie(req):
        return req.cookies.get('session') == 'isolated'
    def same_origin(req):
        return not is_cross_origin_request(req)
    app.include_router(make_panel_research_router(store, valid_session=cookie, allow_cancel=same_origin,
                       allow_submit=same_origin, admission=admission, runner_ready=lambda: enabled[0]))
    app.include_router(make_research_router(ResearchTasks(store, tmp_path, admission=admission), lambda _: '127.0.0.1'))
    _, agent = issue_research_token(tmp_path, 'agent', ['read:research', 'submit:research', 'cancel:research'])
    _, other = issue_research_token(tmp_path, 'other', ['read:research', 'cancel:research'])
    panel, external = '/api/panel/research/v1', '/api/research/v1'
    with TestClient(app, cookies={'session': 'isolated'}) as api:
        req = {'strategy_id': 'strategy'}
        def freeze(request=req):
            res = api.post(f'{panel}/preflight', json=request)
            assert res.status_code == 200, res.text
            return {'plan_id': res.json()['plan_id'], 'idempotency_key': 'same-key'}

        assert not api.get(f'{panel}/capabilities').json()['submission_enabled']
        assert api.post(f'{panel}/preflight', json=req).status_code == 503
        enabled[0] = True
        assert api.post(f'{panel}/preflight', json=req, headers={'Origin': 'https://foreign.invalid'}).status_code == 403
        assert api.post(f'{panel}/preflight', json={'factor_exploration': {'drafts': {}}}).json()['detail']['code'] == 'PANEL_DSL_NOT_ALLOWED'
        stale = freeze()
        version[0] = 'v2'
        assert api.post(f'{panel}/tasks', json=stale).json()['detail']['code'] == 'PLAN_INPUT_DRIFT'
        assert store.pending_count() == 0
        body = freeze()
        response = api.post(f'{panel}/tasks', json=body)
        assert response.status_code == 202, response.text
        job = response.json()
        assert job['source'] == 'panel' and job['category'] == 'strategy'
        assert store.get(job['id'])['config']['subject'] == PANEL_RESEARCH_SUBJECT
        assert api.post(f'{panel}/tasks', json=body).json()['id'] == job['id']
        assert api.post(f"{panel}/tasks/{job['id']}/cancel", headers={'Origin': 'https://foreign.invalid'}).status_code == 403
        headers = {'Authorization': f'Bearer {agent}'}
        draft = {'draft_one': {'formula': 'close'}}
        foreign = api.post(f'{external}/preflight', headers=headers, json={'factor_exploration': {'drafts': draft}}).json()
        assert api.post(f'{panel}/tasks', json={**body, 'plan_id': foreign['plan_id'], 'idempotency_key': 'not-mine'}).status_code == 404
        ext = api.post(f'{external}/tasks', headers=headers, json={**body, 'plan_id': foreign['plan_id']}).json()
        for item in (job, ext):
            assert store.next_queued(research_enabled=True)['id'] == item['id']
            path = store.write_result(item['id'], {'result_id': item['id'] + '-result', 'items': [1, 2]})
            with store.transaction(item['id']) as row:
                row.update(state='succeeded', result_path=path)
        archive_url = f"/tasks/{ext['id']}/result?offset=1&limit=1"
        result = api.get(panel + archive_url).json()
        assert result.pop('drafts') == draft
        assert result == api.get(external + archive_url, headers=headers).json()
        assert api.get(external + archive_url, headers={'Authorization': f'Bearer {other}'}).status_code == 404
        assert api.get(panel + archive_url, headers=headers).status_code == 401
        assert api.get(f'{panel}/tasks?source=panel&category=strategy&status=succeeded').json()['total'] == 1
        page = f'{panel}/tasks?source=external&category=factor&status=succeeded&limit=1'
        assert api.get(page).json()['items'][0]['id'] == ext['id']
        assert api.get(page + '&offset=1').json() == {'items': [], 'total': 1}
