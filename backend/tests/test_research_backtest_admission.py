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
        list_strategies=lambda: [{"id": "demo_strategy", "label": "Demo Strategy"}],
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

    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once", client="test-host")
    assert job["kind"] == MCP_RESEARCH_KIND
    assert job["state"] == "queued"
    assert job["config"]["subject"] == "agent"
    assert job["config"]["backtest"]["strategy_id"] == "demo_strategy"
    assert job["data_revisions"] == state["revisions"]
    again = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="once", client="test-host")
    assert again["id"] == job["id"]
    with pytest.raises(BacktestJobError) as conflict:
        admission.submit(subject="agent", plan_id="0" * 32, idempotency_key="once", client="test-host")
    assert conflict.value.code == "IDEMPOTENCY_CONFLICT"


def test_submit_detects_data_drift_and_expired_plan(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, state = _admission(store, tmp_path)
    request = {"strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16"}
    plan_id, _ = admission.preflight(subject="agent", request=request)
    state["revisions"] = {"stock": "r2:idx", "etf": "e1", "index": "idx"}
    with pytest.raises(BacktestJobError) as drift:
        admission.submit(subject="agent", plan_id=plan_id, idempotency_key="k1", client="test-host")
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
        admission.submit(subject="agent", plan_id=plan_id, idempotency_key="k2", client="test-host")
    assert expired.value.code == "PLAN_EXPIRED"


@pytest.mark.parametrize("mutation, message", [
    ({"params": {"n_entry": 30}, "candidates": [{"n_entry": 30}]}, "不支持批量请求字段 candidates"),
    ({"candidates": []}, "不支持批量请求字段 candidates"),
    ({"candidates": [{"n_entry": 30}]}, "不支持批量请求字段 candidates"),
    ({"validation": {"start": "2024-01-01", "end": "2024-06-30"}}, "不支持批量请求字段 validation"),
    ({"include_baseline": True}, "不支持批量请求字段 include_baseline"),
    ({"objective": "sharpe"}, "不支持批量请求字段 objective"),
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
    with TestClient(app, headers={"Authorization": f"Bearer {token}", "X-Research-Client": "test-host"}) as client:
        caps = client.get(f"{prefix}/capabilities").json()
        assert caps["data_status"]["latest_trading_day"] == "2026-12-16"
        assert caps["request_schemas"]["strategy"]["additionalProperties"] is False
        assert "params" in caps["request_schemas"]["strategy"]["properties"]
        assert "snapshot_ref" not in caps["request_schemas"]["strategy"]["properties"]
        assert caps["operations"]["data_status"] is True
        assert caps["operations"]["evolution_guide"] is True
        assert caps["operations"]["strategy_ranking"] is True
        guide = client.get(f"{prefix}/evolution-guide").json()
        assert guide["version"] == "evolution-v1"
        assert guide["limits"] == caps["limits"]
        assert guide["failure_policy"]
        assert [step["action"] for step in guide["steps"]] == [
            "read_data_and_strategies", "rank_and_choose_strategy", "read_parameters",
            "run_single_request", "iterate", "validate_holdout", "report",
        ]
        assert set(guide["report_fields"]) >= {"strategy_id", "recommended_params", "job_ids"}
        assert client.get(f"{prefix}/data-status").json()["stock_symbols"] == 5225
        ranking = client.get(f"{prefix}/strategies/ranking").json()
        assert ranking["baseline_missing"] == ["demo_strategy"]
        assert ranking["items"][0]["strategy_id"] == "demo_strategy"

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
    with TestClient(app, headers={"Authorization": f"Bearer {token}", "X-Research-Client": "test-host"}) as client:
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
    with TestClient(app, headers={"Authorization": f"Bearer {token}", "X-Research-Client": "test-host"}) as client:
        page = client.get(f"/api/research/v1/tasks/{job['id']}/result?offset=1&limit=1").json()
        assert page["items"] == [2] and page["total"] == 3
        assert client.get(f"/api/research/v1/tasks/{job['id']}/result?section=equity").status_code == 422
        assert client.get(f"/api/research/v1/tasks/{job['id']}/result?limit=101").status_code == 422



def test_ranking_uses_baselines_and_ensure_is_idempotent(tmp_path):
    from app.services.research_strategy_baselines import record_baseline

    store = BacktestJobStore(tmp_path)
    admission, state = _admission(store, tmp_path)
    empty = admission.ranking(subject="agent")
    assert empty["items"][0]["metrics"] is None and empty["items"][0]["rank"] is None
    assert empty["baseline_missing"] == ["demo_strategy"]
    assert empty["pending_jobs"] == []

    first = admission.ranking(subject="agent", ensure=True)
    assert len(first["pending_jobs"]) == 1
    pending_job_id = first["pending_jobs"][0]["job_id"]
    assert first["pending_jobs"][0]["strategy_id"] == "demo_strategy"
    assert first["items"][0]["pending_job_id"] == pending_job_id
    second = admission.ranking(subject="agent", ensure=True)
    assert second["pending_jobs"][0]["job_id"] == pending_job_id
    assert store.pending_count() == 1
    queued = store.get(pending_job_id)
    assert queued["config"]["request"]["strategy_id"] == "demo_strategy"
    assert queued["config"]["request"]["params"] is None

    window = empty["window"]
    record_baseline(
        tmp_path, strategy_id="demo_strategy", start=window["start"], end=window["end"],
        metrics={"sharpe": 1.8, "total_return": 0.25, "n_trades": 12, "max_drawdown": -0.08},
        params={}, job_id=pending_job_id, data_revisions=state["revisions"],
        strategy_digest="a" * 64,
    )
    ranked = admission.ranking(subject="agent")
    assert ranked["baseline_missing"] == []
    item = ranked["items"][0]
    assert item["rank"] == 1 and item["stale"] is False
    assert item["metrics"]["sharpe"] == 1.8 and item["sample_sufficient"] is True
    assert item["baseline_job_id"] == pending_job_id

    # 数据版本变化后基线失效，不再参与排名
    state["revisions"] = {"stock": "r2:idx", "etf": "e1", "index": "idx"}
    stale = admission.ranking(subject="agent")
    assert stale["baseline_missing"] == ["demo_strategy"]
    assert stale["items"][0]["stale"] is True
    assert stale["items"][0]["stale_reason"] == "data_revisions_changed"


def test_single_parameter_job_runs_and_records_baseline(tmp_path, monkeypatch):
    from app.api import backtest_jobs

    store = BacktestJobStore(tmp_path)
    admission, state = _admission(store, tmp_path)
    request = {"strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16"}
    plan_id, _ = admission.preflight(subject="agent", request=request)
    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="run-single", client="test-host")

    calls = []

    def fake_run(task, progress_cb=None, cancel_event=None):
        cfg = task["config"]
        calls.append(cfg)
        return {
            "run_id": "r1", "config": cfg,
            "stats": {"total_return": 0.05, "annual_return": 0.06, "sharpe": 0.5,
                      "max_drawdown": -0.1, "win_rate": 0.5, "n_trades": 6, "n_days": 20},
            "equity_curve": [], "drawdown_curve": [], "trades": [], "per_symbol_stats": [],
            "strategy_info": {"id": "demo_strategy"}, "elapsed_ms": 10,
            "evidence": {"run_id": "r1", "config_sha256": "c" * 64},
        }

    monkeypatch.setattr("app.backtest.worker.run_worker_task", fake_run)
    monkeypatch.setattr(backtest_jobs, "_daily_data_revisions", lambda: state["revisions"])
    monkeypatch.setattr("app.services.heavy_job_limiter._memory_admission_ok", lambda: True)
    backtest_jobs._run_job(job, store)

    saved = store.get(job["id"])
    assert saved["state"] == "succeeded" and saved["result_path"]
    assert len(calls) == 1 and calls[0]["params"] is None
    archive = store.read_result(job["id"])
    assert archive["stats"]["sharpe"] == 0.5 and "batch" not in archive

    # 成功任务落盘基线后，排名可直接读取
    ranked = admission.ranking(subject="agent", start="2025-12-16", end="2026-12-16")
    assert ranked["baseline_missing"] == []
    assert ranked["items"][0]["metrics"]["sharpe"] == 0.5
    assert ranked["items"][0]["baseline_job_id"] == job["id"]



def test_preflight_rejects_blocked_strategy(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    admission.describe_strategy = lambda strategy_id: {
        "strategy_id": strategy_id, "strategy_version": "a" * 64,
        "backtest_block_reason": "当前回测引擎不支持连亏冷却；关闭连亏冷却后才能回测。",
        "parameter_domain": _domain(),
    }
    with pytest.raises(ValueError, match="策略当前不可回测"):
        admission.preflight(subject="agent", request={
            "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
            "params": {"n_entry": 10},
        })



def test_research_defaults_disable_cooldown_and_reject_explicit_enable(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)

    def describe(strategy_id):
        return {"strategy_id": strategy_id, "strategy_version": "a" * 64,
                "backtest_block_reason": None,
                "research_default_overrides": {"cooldown_loss_streak": None, "cooldown_days": None},
                "cooldown_loss_streak": 2, "cooldown_days": 3,
                "parameter_domain": _domain()}

    admission.describe_strategy = describe
    request = {"strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
               "params": {"n_entry": 20}}
    plan_id, plan = admission.preflight(subject="agent", request=request)
    public = plan.snapshot()
    assert public["request"]["overrides"] == {"cooldown_loss_streak": None, "cooldown_days": None}
    saved = store.get_research_plan("agent", plan_id)
    assert saved["config"]["overrides"] == {"cooldown_loss_streak": None, "cooldown_days": None}

    with pytest.raises(ValueError, match="不支持连亏冷却"):
        admission.preflight(subject="agent", request={
            **request, "overrides": {"cooldown_loss_streak": 2, "cooldown_days": 3}})

    plan_id, plan = admission.preflight(subject="agent", request={
        **request, "overrides": {"cooldown_loss_streak": None}})
    assert plan.snapshot()["request"]["overrides"] == {
        "cooldown_loss_streak": None, "cooldown_days": None}


def test_matrix_candidate_allows_cooldown_strategy_with_research_default(tmp_path):
    from types import SimpleNamespace

    from app.services.research_native_adapters import _matrix_candidate

    strategy = SimpleNamespace(execution_backend="matrix_native", meta={"id": "cooldown_demo"},
                               regime_phases=(), cooldown_loss_streak=2, cooldown_days=3)
    assert _matrix_candidate(strategy) is True




def test_failed_task_exposes_sanitized_error_in_status_and_result(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    tasks = ResearchTasks(store, tmp_path, admission=_LegacyAdmission(), backtest_admission=admission,
                          runner_ready=lambda: True, discover_inputs=lambda subject, kind: iter(()))
    app = FastAPI()
    app.include_router(make_research_router(tasks, lambda _: "127.0.0.1"))
    _, token = api_tokens.issue_research_token(tmp_path, "agent", SCOPES)
    prefix = "/api/research/v1"
    with TestClient(app, headers={"Authorization": f"Bearer {token}", "X-Research-Client": "test-host"}) as client:
        plan = client.post(f"{prefix}/preflight", json={
            "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16"}).json()
        job = client.post(f"{prefix}/tasks", json={"plan_id": plan["plan_id"],
                                                    "idempotency_key": "failed-once"}).json()
        with store.transaction(job["id"]) as row:
            row.update(
                state="failed", finished_at=now(),
                error="所有候选回测均失败: #0: 在指定区间内未产生买入信号; "
                      "#1: 内部 /workspace/secret/engine.py 失败 " + "x" * 500,
            )
        status = client.get(f"{prefix}/tasks/{job['id']}").json()
        assert status["stop_reason"] == "RESEARCH_EXECUTION_FAILED"
        assert "未产生买入信号" in status["error"] and "/workspace" not in status["error"]
        assert len(status["error"]) <= 300 and status["error"].endswith("…")
        result = client.get(f"{prefix}/tasks/{job['id']}/result").json()
        assert result["state"] == "failed" and result["section"] == "summary"
        assert result["stop_reason"] == "RESEARCH_EXECUTION_FAILED"
        assert result["error"] == status["error"]
        # 非失败任务不出现 error 字段，旧行为不变
        ok_job = client.post(f"{prefix}/tasks", json={"plan_id": plan["plan_id"],
                                                       "idempotency_key": "ok-once"}).json()
        assert "error" not in client.get(f"{prefix}/tasks/{ok_job['id']}").json()




