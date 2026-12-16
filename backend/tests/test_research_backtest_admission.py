"""V1 strategy research on the page-style backtest chain (workspace data)."""
from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.research_tasks import make_research_router
from app.services import api_tokens
from app.services.backtest_job_store import (
    AGENT_RESEARCH_KIND,
    MCP_RESEARCH_KIND,
    BacktestJobError,
    BacktestJobStore,
    now,
)
from app.services.research_access import ResearchTasks
from app.services.research_backtest_admission import StrategyBacktestAdmission

SCOPES = ["read:research", "submit:research", "cancel:research"]


def _domain():
    return {
        "rules_version": "test",
        "parameters": {
            "n_entry": {
                "id": "n_entry", "type": "int", "default": 20, "baseline": 20,
                "optimizable": True, "reason": None, "source": "declared",
                "min": 5, "max": 60, "step": 1,
            },
            "flag": {
                "id": "flag", "type": "bool", "default": True, "baseline": True,
                "optimizable": False, "reason": "regime_parameter", "options": [False, True],
            },
        },
    }


def _admission(store, tmp_path, *, revisions=None):
    state = {"revisions": revisions or {"stock": "r1:idx", "etf": "e1", "index": "idx"}}

    def describe(strategy_id):
        if strategy_id != "demo_strategy":
            raise ValueError("unknown strategy")
        return {"strategy_id": strategy_id, "strategy_version": "a" * 64,
                "parameter_domain": _domain()}

    admission = StrategyBacktestAdmission(
        store, tmp_path, describe_strategy=describe,
        data_status=lambda: {
            "latest_trading_day": "2026-12-16", "earliest_trading_day": "2010-01-01",
            "stock_symbols": 5225, "data_revisions": state["revisions"],
            "matrix_cache_enabled": True, "range_guard_max_days": None,
        },
        revisions=lambda: state["revisions"],
        known_symbols=lambda: {"600000.SH", "000001.SZ"},
    )
    return admission, state


def test_strategy_preflight_is_metadata_only_and_plan_freezes_versions(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, state = _admission(store, tmp_path)
    request = {
        "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
        "params": {"n_entry": 30, "flag": True},
    }
    plan_id, plan = admission.preflight(subject="agent", request=request)
    public = plan.snapshot()
    assert plan.budget.total_calls == 1
    assert public["mode"] == "strategy_backtest"
    assert public["strategy_id"] == "demo_strategy"
    assert public["strategy_digest"] == "a" * 64
    assert public["data_revisions"] == state["revisions"]
    assert public["symbols"] is None and public["symbols_count"] == 5225
    assert public["params"] == {"n_entry": 30, "flag": True}
    assert len(public["config_sha256"]) == 64
    assert store.pending_count() == 0
    saved = store.get_research_plan("agent", plan_id)
    assert saved["config"]["strategy_id"] == "demo_strategy"
    assert saved["config"]["end"] == "2026-12-16"

    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once")
    assert job["kind"] == MCP_RESEARCH_KIND
    assert job["state"] == "queued"
    assert job["config"]["subject"] == "agent"
    assert job["config"]["backtest"]["strategy_id"] == "demo_strategy"
    assert job["data_revisions"] == state["revisions"]
    again = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once")
    assert again["id"] == job["id"]
    with pytest.raises(BacktestJobError) as conflict:
        admission.submit(subject="agent", plan_id="0" * 32, idempotency_key="once")
    assert conflict.value.code == "IDEMPOTENCY_CONFLICT"


def test_submit_detects_data_drift_and_expired_plan(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, state = _admission(store, tmp_path)
    request = {"strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16"}
    plan_id, _ = admission.preflight(subject="agent", request=request)
    state["revisions"] = {"stock": "r2:idx", "etf": "e1", "index": "idx"}
    with pytest.raises(BacktestJobError) as drift:
        admission.submit(subject="agent", plan_id=plan_id, idempotency_key="k1")
    assert drift.value.code == "PLAN_INPUT_DRIFT"
    assert store.pending_count() == 0

    state["revisions"] = {"stock": "r1:idx", "etf": "e1", "index": "idx"}
    plan_id, _ = admission.preflight(subject="agent", request=request)
    with store.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT snapshot FROM agent_research_plans WHERE id=?", (plan_id,)).fetchone()
        snapshot = json.loads(row[0])
        snapshot["expires_at"] = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        conn.execute("UPDATE agent_research_plans SET snapshot=? WHERE id=?", (json.dumps(snapshot), plan_id))
        conn.commit()
    with pytest.raises(BacktestJobError) as expired:
        admission.submit(subject="agent", plan_id=plan_id, idempotency_key="k2")
    assert expired.value.code == "PLAN_EXPIRED"


@pytest.mark.parametrize("mutation, message", [
    ({"candidates": [{"n_entry": 30}]}, "策略回测请求不合法"),
    ({"snapshot_ref": {"job_id": "a" * 64, "node_id": "prices", "snapshot_id": "b" * 64}}, "策略回测请求不合法"),
    ({"params": {"n_entry": 100}}, "params 不合法"),
    ({"params": {"unknown": 1}}, "params 不合法"),
    ({"symbols": []}, "symbols 不能为空列表"),
    ({"symbols": ["600000.SH", "600000.SH"]}, "symbols 含重复标的"),
    ({"symbols": ["999999.SH"]}, "未知标的"),
    ({"start": "2026-12-16", "end": "2025-12-16"}, "开始日期不能晚于结束日期"),
    ({"end": "2026-12-17"}, "晚于最新可用交易日"),
    ({"symbols": [f"{i:06d}.SZ" for i in range(11)]}, "最多 10 只"),
])
def test_strategy_preflight_rejects_invalid_requests(tmp_path, mutation, message):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    request = {"strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16", **mutation}
    with pytest.raises((ValueError, BacktestJobError)) as exc:
        admission.preflight(subject="agent", request=request)
    if isinstance(exc.value, ValueError):
        assert message in str(exc.value)
    assert store.pending_count() == 0


def _sample_result():
    return {
        "run_id": "run1",
        "config": {"strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16"},
        "stats": {"total_return": 0.12, "annual_return": 0.11, "sharpe": 1.2,
                  "max_drawdown": -0.05, "win_rate": 0.55, "n_trades": 2, "n_days": 2},
        "equity_curve": [
            {"date": "2025-12-17", "value": 1.01, "positions": 1},
            {"date": "2025-12-18", "value": 1.02, "positions": 2},
        ],
        "drawdown_curve": [
            {"date": "2025-12-17", "value": -0.01},
            {"date": "2025-12-18", "value": 0.0},
        ],
        "trades": [
            {"symbol": "600000.SH", "entry_date": "2025-12-17", "exit_date": "2025-12-18",
             "entry_price": 10.0, "exit_price": 10.5, "pnl_pct": 0.05, "duration": 1,
             "exit_reason": "signal", "pnl_amount": 500.0, "internal": "hidden"},
            {"symbol": "000001.SZ", "entry_date": "2025-12-17", "exit_date": "2025-12-18",
             "entry_price": 5.0, "exit_price": 4.9, "pnl_pct": -0.02, "duration": 1,
             "exit_reason": "stop", "pnl_amount": -100.0},
        ],
        "per_symbol_stats": [
            {"symbol": "600000.SH", "n_trades": 1, "total_return": 0.05, "win_rate": 1.0,
             "best": 0.05, "worst": 0.05},
        ],
        "strategy_info": {"id": "demo_strategy"},
        "elapsed_ms": 1234.5,
        "evidence": {"run_id": "run1", "config_sha256": "c" * 64, "strategy": {"id": "demo_strategy"},
                     "data": {"revisions": {"stock": "r1"}}, "lookahead": {"passed": True},
                     "reproducibility_sha256": "d" * 64, "runtime": {"secret": "omit"},
                     "limitations": []},
    }


class _LegacyAdmission:
    def __init__(self):
        self.calls = []

    def preflight(self, *, subject, request):
        self.calls.append(request)
        raise ValueError("legacy called")


def test_v1_router_routes_strategy_to_backtest_and_keeps_factor_legacy(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, state = _admission(store, tmp_path)
    legacy = _LegacyAdmission()
    tasks = ResearchTasks(store, tmp_path, admission=legacy, backtest_admission=admission,
                          runner_ready=lambda: True,
                          describe_strategy=lambda sid: {"strategy_id": sid, "strategy_version": "a" * 64,
                                                         "parameter_domain": _domain()},
                          discover_inputs=lambda subject, kind: iter(()))
    app = FastAPI()
    app.include_router(make_research_router(tasks, lambda _: "127.0.0.1"))
    owner, token = api_tokens.issue_research_token(tmp_path, "agent", SCOPES)
    other, other_token = api_tokens.issue_research_token(tmp_path, "other", SCOPES)
    prefix = "/api/research/v1"
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        caps = client.get(f"{prefix}/capabilities").json()
        assert caps["data_status"]["latest_trading_day"] == "2026-12-16"
        assert caps["request_schemas"]["strategy"]["additionalProperties"] is False
        assert "params" in caps["request_schemas"]["strategy"]["properties"]
        assert "snapshot_ref" not in caps["request_schemas"]["strategy"]["properties"]
        assert caps["operations"]["data_status"] is True
        assert client.get(f"{prefix}/data-status").json()["stock_symbols"] == 5225

        body = {"strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
                "params": {"n_entry": 30}}
        frozen = client.post(f"{prefix}/preflight", json=body)
        assert frozen.status_code == 200, frozen.text
        payload = frozen.json()
        assert payload["evaluation_calls"] == 1 and payload["mode"] == "strategy_backtest"
        assert legacy.calls == []

        # 因子/快照请求仍转旧准入
        legacy_req = {"snapshot_ref": {"job_id": "a" * 64, "node_id": "prices", "snapshot_id": "b" * 64},
                      "start": "2025-01-01", "end": "2025-02-01", "factor_ids": ["f1"],
                      "factor_mode": "exploration"}
        assert client.post(f"{prefix}/preflight", json=legacy_req).status_code == 422
        assert legacy.calls == [legacy_req]

        submitted = client.post(f"{prefix}/tasks", json={"plan_id": payload["plan_id"],
                                                          "idempotency_key": "once"})
        assert submitted.status_code == 202, submitted.text
        job = submitted.json()
        assert job["state"] == "queued" and job["evaluation_calls"] == 1
        job_id = job["id"]
        assert store.get(job_id)["kind"] == MCP_RESEARCH_KIND

        assert client.get(f"{prefix}/tasks/{job_id}/result").status_code == 409
        result_path = store.write_result(job_id, _sample_result())
        with store.transaction(job_id) as row:
            row.update(state="succeeded", result_path=result_path, finished_at=now())

        summary = client.get(f"{prefix}/tasks/{job_id}/result").json()
        assert summary["section"] == "summary"
        assert summary["metrics"]["total_return"] == 0.12 and summary["metrics"]["elapsed_ms"] == 1234.5
        assert summary["evidence"]["config_sha256"] == "c" * 64
        assert "runtime" not in summary["evidence"]
        assert summary["data_revisions"] == state["revisions"]

        equity = client.get(f"{prefix}/tasks/{job_id}/result?section=equity").json()
        assert equity["total"] == 2 and equity["items"][0] == {
            "date": "2025-12-17", "value": 1.01, "drawdown": -0.01, "positions": 1}
        page = client.get(f"{prefix}/tasks/{job_id}/result?section=trades&limit=1").json()
        assert page["total"] == 2 and page["next_offset"] == 1
        assert "internal" not in page["items"][0]
        assert client.get(f"{prefix}/tasks/{job_id}/result?section=per_symbol").json()["total"] == 1
        assert client.get(f"{prefix}/tasks/{job_id}/result?section=bad").status_code == 422
        assert client.get(f"{prefix}/tasks/{job_id}/result?section=trades&limit=501").status_code == 422

        history = client.get(f"{prefix}/tasks").json()
        assert history["total"] == 1 and history["items"][0]["id"] == job_id
        status = client.get(f"{prefix}/tasks/{job_id}").json()
        assert status["state"] == "succeeded" and status["stop_reason"] is None

        other_headers = {"Authorization": f"Bearer {other_token}"}
        assert client.get(f"{prefix}/tasks/{job_id}/result?section=summary",
                          headers=other_headers).status_code == 404
        assert client.get(f"{prefix}/tasks/{job_id}", headers=other_headers).status_code == 404
        assert client.post(f"{prefix}/tasks/{job_id}/cancel", headers=other_headers).status_code == 404


def test_v1_cancel_mcp_research_job(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    tasks = ResearchTasks(store, tmp_path, admission=_LegacyAdmission(), backtest_admission=admission,
                          runner_ready=lambda: True,
                          discover_inputs=lambda subject, kind: iter(()))
    app = FastAPI()
    app.include_router(make_research_router(tasks, lambda _: "127.0.0.1"))
    _, token = api_tokens.issue_research_token(tmp_path, "agent", SCOPES)
    prefix = "/api/research/v1"
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        plan = client.post(f"{prefix}/preflight", json={
            "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16"}).json()
        job = client.post(f"{prefix}/tasks", json={"plan_id": plan["plan_id"],
                                                    "idempotency_key": "cancel"}).json()
        assert client.post(f"{prefix}/tasks/{job['id']}/cancel").json() == {"accepted": True}
        assert store.get(job["id"])["state"] == "cancelled"
        assert client.post(f"{prefix}/tasks/{job['id']}/cancel").json() == {"accepted": False}


def test_factor_result_section_unchanged(tmp_path):
    store = BacktestJobStore(tmp_path)
    owner, token = api_tokens.issue_research_token(tmp_path, "agent", SCOPES)
    subject = owner["research_subject"]
    job = store.submit_research(subject=subject, idempotency_key="factor", plan_fingerprint="f",
                                config={"subject": subject})
    result_path = store.write_result(job["id"], {"result_id": "r", "items": [1, 2, 3]})
    with store.transaction(job["id"]) as row:
        row.update(state="succeeded", result_path=result_path, finished_at=now())
    tasks = ResearchTasks(store, tmp_path, admission=_LegacyAdmission(), runner_ready=lambda: True)
    app = FastAPI()
    app.include_router(make_research_router(tasks, lambda _: "127.0.0.1"))
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        page = client.get(f"/api/research/v1/tasks/{job['id']}/result?offset=1&limit=1").json()
        assert page["items"] == [2] and page["total"] == 3
        assert client.get(f"/api/research/v1/tasks/{job['id']}/result?section=equity").status_code == 422
        assert client.get(f"/api/research/v1/tasks/{job['id']}/result?limit=101").status_code == 422
