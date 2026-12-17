"""策略研究锁（租约）、人工锁与按策略历史回测。"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.research_tasks import make_research_router
from app.services import api_tokens
from app.services.backtest_job_store import (
    MCP_RESEARCH_KIND,
    BacktestJobError,
    BacktestJobStore,
    now,
)
from app.services.research_access import ResearchTasks
from test_research_backtest_admission import SCOPES, _LegacyAdmission, _admission

REQUEST = {"strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16"}


def _submit(admission, *, key: str, client: str | None = "PC-A", request=REQUEST):
    plan_id, _ = admission.preflight(subject="agent", request=request)
    return admission.submit(subject="agent", plan_id=plan_id, idempotency_key=key, client=client)


def _router(store, admission, tmp_path):
    tasks = ResearchTasks(store, tmp_path, admission=_LegacyAdmission(), backtest_admission=admission,
                          runner_ready=lambda: True, discover_inputs=lambda subject, kind: iter(()))
    app = FastAPI()
    app.include_router(make_research_router(tasks, lambda _: "127.0.0.1"))
    _, token = api_tokens.issue_research_token(tmp_path, "agent", SCOPES)
    return TestClient(app, headers={"Authorization": f"Bearer {token}"})


def test_lease_blocks_other_client_and_releases(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    first = _submit(admission, key="a1", client="PC-A")
    state = store.strategy_research_state("demo_strategy")
    assert state["state"] == "queued"
    assert state["lease"]["state"] == "active" and state["lease"]["client"] == "PC-A"
    assert state["active_job"]["job_id"] == first["id"]

    # 同一台电脑可继续提交（仍是同一把锁）
    second = _submit(admission, key="a2", client="PC-A")
    assert store.strategy_research_state("demo_strategy")["lease"]["last_job_id"] == second["id"]

    # 另一台电脑提交被明确拒绝
    with pytest.raises(BacktestJobError) as busy:
        _submit(admission, key="b1", client="PC-B")
    assert busy.value.code == "STRATEGY_BUSY" and "PC-A" in str(busy.value)
    assert store.find_request(store.research_request_key("agent", "b1")) is None

    # 非持有者释放无效；持有者释放后其它电脑可获取
    denied = store.release_strategy_lease("demo_strategy", "agent", "PC-B")
    assert denied["released"] is False and denied["holder_client"] == "PC-A"
    assert store.release_strategy_lease("demo_strategy", "agent", "PC-A")["released"] is True
    assert store.strategy_research_state("demo_strategy")["state"] == "idle"
    third = _submit(admission, key="b2", client="PC-B")
    assert store.strategy_research_state("demo_strategy")["lease"]["client"] == "PC-B"
    assert third["id"]


def test_lease_requires_client_and_expires(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    with pytest.raises(BacktestJobError) as missing:
        _submit(admission, key="k1", client=None)
    assert missing.value.code == "CLIENT_REQUIRED"
    assert store.pending_count() == 0

    _submit(admission, key="k2", client="PC-A")
    expired = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    with store.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE strategy_research_leases SET expires_at=? WHERE strategy_id=?",
                     (expired, "demo_strategy"))
        conn.commit()
    state = store.strategy_research_state("demo_strategy")
    assert state["lease"]["state"] == "expired" and state["state"] == "idle"
    _submit(admission, key="k3", client="PC-B")
    assert store.strategy_research_state("demo_strategy")["lease"]["client"] == "PC-B"


def test_manual_lock_releases_lease_and_blocks_submit(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    _submit(admission, key="a1", client="PC-A")
    lock = store.lock_strategy("demo_strategy", reason="人工核查", locked_by="面板")
    assert lock["reason"] == "人工核查"
    state = store.strategy_research_state("demo_strategy")
    assert state["state"] == "locked" and state["lock"]["locked"] is True
    assert state["lease"]["state"] == "released"
    assert state["lease"]["release_reason"] == "manual_lock"
    with pytest.raises(BacktestJobError) as locked:
        _submit(admission, key="b1", client="PC-B")
    assert locked.value.code == "STRATEGY_LOCKED" and "人工核查" in str(locked.value)
    with pytest.raises(BacktestJobError) as again:
        store.lock_strategy("demo_strategy", reason="重复", locked_by="面板")
    assert again.value.code == "ALREADY_LOCKED"
    assert store.unlock_strategy("demo_strategy") is True
    assert store.strategy_research_state("demo_strategy")["state"] == "idle"
    assert _submit(admission, key="b2", client="PC-B")["id"]


def test_http_submit_release_and_headers(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    with _router(store, admission, tmp_path) as client:
        plan = client.post("/api/research/v1/preflight", json=REQUEST).json()
        # 缺少本机标识
        bad = client.post("/api/research/v1/tasks", json={"plan_id": plan["plan_id"], "idempotency_key": "n1"})
        assert bad.status_code == 400 and bad.json()["detail"]["code"] == "CLIENT_REQUIRED"

        headers_a = {"X-Research-Client": "PC-A"}
        ok = client.post("/api/research/v1/tasks", headers=headers_a,
                         json={"plan_id": plan["plan_id"], "idempotency_key": "a1"})
        assert ok.status_code == 202, ok.text
        busy = client.post("/api/research/v1/tasks", headers={"X-Research-Client": "PC-B"},
                           json={"plan_id": plan["plan_id"], "idempotency_key": "b1"})
        assert busy.status_code == 409 and busy.json()["detail"]["code"] == "STRATEGY_BUSY"

        # 其它电脑释放不生效
        other = client.post("/api/research/v1/strategies/demo_strategy/release",
                            headers={"X-Research-Client": "PC-B"})
        assert other.status_code == 200 and other.json()["released"] is False
        mine = client.post("/api/research/v1/strategies/demo_strategy/release", headers=headers_a)
        assert mine.status_code == 200 and mine.json()["released"] is True

        # 历史带策略与参数信息
        history = client.get("/api/research/v1/tasks?strategy_id=demo_strategy").json()
        assert history["total"] == 1
        row = history["items"][0]
        assert row["strategy_id"] == "demo_strategy"
        assert row["params"] is None and row["is_baseline"] is True
        assert row["start"] == "2025-12-16" and row["end"] == "2026-12-16"


def test_ranking_reports_state_and_excludes_studied(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    before = admission.ranking(subject="agent")
    item = before["items"][0]
    assert item["research_state"]["state"] == "idle" and item["studied"] is False

    _submit(admission, key="a1", client="PC-A")
    _submit(admission, key="a2", client="PC-A", request={**REQUEST, "params": {"n_entry": 30}})
    after = admission.ranking(subject="agent")
    item = after["items"][0]
    assert item["studied"] is True
    assert item["research_state"]["state"] == "queued" and item["research_state"]["client"] == "PC-A"
    assert admission.ranking(subject="agent", exclude_studied=True)["items"] == []


def test_strategy_history_aggregates_panel_and_mcp_with_baseline_delta(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    # MCP 基线 + MCP 候选
    baseline = _submit(admission, key="base", client="PC-A")
    candidate = _submit(admission, key="cand", client="PC-A",
                        request={**REQUEST, "params": {"n_entry": 30}})
    base_path = store.write_result(baseline["id"], {"stats": {"sharpe": 1.0}})
    cand_path = store.write_result(candidate["id"], {"stats": {"sharpe": 1.5}})
    with store.transaction(baseline["id"]) as row:
        row.update(state="succeeded", result_path=base_path, finished_at=now(),
                   metrics={"sharpe": 1.0, "total_return": 0.10, "max_drawdown": -0.05,
                            "win_rate": 0.5, "n_trades": 20, "elapsed_ms": 100})
    with store.transaction(candidate["id"]) as row:
        row.update(state="succeeded", result_path=cand_path, finished_at=now(),
                   metrics={"sharpe": 1.5, "total_return": 0.20, "max_drawdown": -0.04,
                            "win_rate": 0.6, "n_trades": 25, "elapsed_ms": 90})
    # 页面普通回测（默认参数）
    panel = store.create(request_key="panel-1", kind="strategy", config={
        "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
        "params": None, "overrides": None,
    })
    with store.transaction(panel["id"]) as row:
        row.update(state="succeeded", finished_at=now(),
                   metrics={"sharpe": 0.8, "total_return": 0.05, "n_trades": 10})

    items, total, next_offset = store.list_strategy_backtests("demo_strategy")
    assert total == 3 and next_offset is None
    by_id = {item["job_id"]: item for item in items}
    base_item = by_id[baseline["id"]]
    cand_item = by_id[candidate["id"]]
    assert base_item["source"] == "mcp_baseline" and base_item["is_baseline"] is True
    assert base_item["vs_baseline"] is None
    assert cand_item["source"] == "mcp_candidate"
    assert cand_item["params"] == {"n_entry": 30}
    # 同区间最近一次成功的默认参数任务（这里是更晚提交的页面回测）作为基线
    assert cand_item["vs_baseline"]["sharpe"] == pytest.approx(0.7)
    assert cand_item["vs_baseline"]["total_return"] == pytest.approx(0.15)
    assert by_id[panel["id"]]["source"] == "panel"

    better, better_total, _ = store.list_strategy_backtests("demo_strategy", only_better=True)
    assert better_total == 1 and better[0]["job_id"] == candidate["id"]
    mcp_only, mcp_total, _ = store.list_strategy_backtests("demo_strategy", source="mcp_candidate")
    assert mcp_total == 1 and mcp_only[0]["job_id"] == candidate["id"]
    failed, failed_total, _ = store.list_strategy_backtests("demo_strategy", status="failed")
    assert failed_total == 0 and failed == []
    page, page_total, nxt = store.list_strategy_backtests("demo_strategy", offset=0, limit=2)
    assert len(page) == 2 and page_total == 3 and nxt == 2
