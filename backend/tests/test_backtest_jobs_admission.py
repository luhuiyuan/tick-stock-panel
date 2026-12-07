"""回测任务队列的提交限流只应作用于真正新建任务的接口。

回归: 曾把 admit_request 挂到全部端点, 前端 1.5s 轮询在 60s 内轻松超过
30 次上限, 读接口被误判为"新建计算任务过于频繁" (503)。
修复后仅 /submit 与 /retry 计入配额, list/get/result/cancel/delete 免费。
"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import backtest_jobs as jobs


@pytest.fixture
def app_with_counter(monkeypatch, tmp_path):
    calls = []

    def counting_admit(request, cookie_name):
        calls.append(request.url.path)

    monkeypatch.setattr(jobs, "admit_request", counting_admit)
    # 隔离 store 到临时目录
    monkeypatch.setattr(jobs, "_store", None)
    monkeypatch.setattr(jobs.settings, "data_dir", tmp_path)
    # 阻止 owner 线程真的启动计算
    monkeypatch.setattr(jobs, "_owner_started", True, raising=False)

    app = FastAPI()
    app.include_router(jobs.router)
    return TestClient(app), calls


def test_read_endpoints_do_not_consume_submission_budget(app_with_counter):
    client, calls = app_with_counter
    # 读接口: 重复请求不应触发提交限流
    for _ in range(5):
        assert client.get("/api/backtest-jobs/list").status_code == 200
    assert client.get("/api/backtest-jobs/does-not-exist").status_code == 404
    assert calls == [], f"读接口不应计入提交配额, 实际: {calls}"


def test_submit_consumes_budget(app_with_counter):
    client, calls = app_with_counter
    # submit 即使参数不合法 (400), 也应在入口处计入配额
    resp = client.post("/api/backtest-jobs/submit", json={"kind": "nope", "config": {}})
    assert resp.status_code in (400, 404, 422)
    assert calls == ["/api/backtest-jobs/submit"]


@pytest.mark.parametrize("config", [
    {"research_strategy": {"entry_signals": ["a"]}},
    {"strategy_id": "test", "entry_signal_logic": "and"},
    {},
])
def test_submit_only_accepts_formal_strategy_inputs(app_with_counter, config):
    client, _ = app_with_counter
    response = client.post("/api/backtest-jobs/submit", json={"kind": "strategy", "config": config})
    assert response.status_code == 400
    assert client.get("/api/backtest-jobs/list").json().get("jobs", []) == []


@pytest.mark.parametrize("kind", ["signal_assessment", "signal_scan"])
def test_regular_submit_cannot_enqueue_standard_signal_jobs(app_with_counter, kind):
    client, _ = app_with_counter
    response = client.post("/api/backtest-jobs/submit", json={"kind": kind, "config": {}})
    assert response.status_code in (400, 422)
    assert client.get("/api/backtest-jobs/list").json()["jobs"] == []
