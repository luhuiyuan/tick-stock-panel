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
    ({"params": {"n_entry": 30}, "candidates": [{"n_entry": 30}]}, "策略回测请求不合法"),
    ({"candidates": []}, "策略回测请求不合法"),
    ({"candidates": [{"n_entry": 30}, {"n_entry": 30}]}, "与前面的候选重复"),
    ({"candidates": [{"n_entry": 999}]}, "candidates[0] 不合法"),
    ({"validation": {"start": "2024-01-01", "end": "2024-06-30"}}, "策略回测请求不合法"),
    ({"candidates": [{"n_entry": 30}], "validation": {"start": "2026-01-01", "end": "2026-03-01"}}, "复核区间不能与主区间重叠"),
    ({"candidates": [{"n_entry": 30}], "validation": {"start": "2024-06-01", "end": "2023-01-01"}}, "复核区间开始日期不能晚于结束日期"),
    ({"candidates": [{"n_entry": 30}], "validation": {"start": "2024-01-01", "end": "2026-12-17"}}, "复核区间结束日期"),
    ({"candidates": [{"n_entry": 30}], "include_baseline": False,
      "validation": {"start": "2024-01-01", "end": "2024-06-30", "top_k": 2}}, "validation.top_k 不能超过候选数量"),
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
        assert caps["operations"]["strategy_ranking"] is True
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


def test_batch_preflight_freezes_candidates_baseline_and_validation(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, state = _admission(store, tmp_path)
    request = {
        "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
        "candidates": [{"n_entry": 10}, {"n_entry": 30}],
        "include_baseline": True, "objective": "total_return",
        "validation": {"start": "2024-01-01", "end": "2024-12-31", "top_k": 1},
    }
    plan_id, plan = admission.preflight(subject="agent", request=request)
    public = plan.snapshot()
    assert public["mode"] == "strategy_backtest"
    assert public["candidates"] == [
        {"params": None, "is_baseline": True},
        {"params": {"n_entry": 10}, "is_baseline": False},
        {"params": {"n_entry": 30}, "is_baseline": False},
    ]
    assert public["objective"] == "total_return"
    assert public["validation"] == {"start": "2024-01-01", "end": "2024-12-31", "top_k": 1}
    assert plan.budget.total_calls == 5
    saved = store.get_research_plan("agent", plan_id)
    entries = saved["batch"]["entries"]
    assert len(entries) == 3 and entries[0]["is_baseline"] is True
    assert entries[1]["config"]["params"] == {"n_entry": 10}
    assert entries[2]["config"]["params"] == {"n_entry": 30}

    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="batch")
    assert job["config"]["evaluation_calls"] == 5
    assert job["config"]["backtest"]["strategy_id"] == "demo_strategy"
    assert len(job["config"]["batch"]["entries"]) == 3
    assert job["config"]["batch"]["objective"] == "total_return"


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


def test_batch_job_runs_candidates_validation_and_records_baseline(tmp_path, monkeypatch):
    import threading

    from app.api import backtest_jobs

    store = BacktestJobStore(tmp_path)
    admission, state = _admission(store, tmp_path)
    request = {
        "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
        "candidates": [{"n_entry": 10}, {"n_entry": 30}],
        "validation": {"start": "2024-01-01", "end": "2024-12-31", "top_k": 1},
    }
    plan_id, _ = admission.preflight(subject="agent", request=request)
    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="run-batch")
    calls = []

    def fake_run(task, progress_cb=None, cancel_event=None):
        cfg = task["config"]
        params = cfg.get("params") or {}
        n = params.get("n_entry", 20)
        validation = cfg["start"] == "2024-01-01"
        calls.append((n, cfg["start"], cfg["end"]))
        sharpe = (1.2 + (n - 20) * 0.001) if validation else (0.5 + (n - 20) * 0.01)
        return {
            "run_id": f"r{n}", "config": cfg,
            "stats": {"total_return": sharpe / 10, "annual_return": sharpe / 5,
                      "sharpe": sharpe, "max_drawdown": -0.1, "win_rate": 0.5,
                      "n_trades": 6, "n_days": 20},
            "equity_curve": [], "drawdown_curve": [], "trades": [], "per_symbol_stats": [],
            "strategy_info": {"id": "demo_strategy"}, "elapsed_ms": 10,
            "evidence": {"run_id": f"r{n}", "config_sha256": "c" * 64},
        }

    monkeypatch.setattr("app.backtest.worker.run_worker_task", fake_run)
    progress = []
    archive = backtest_jobs._run_strategy_batch_job(job["config"], progress.append, threading.Event())
    assert "error" not in archive
    rows = archive["candidates"]
    assert [row["params"] for row in rows] == [None, {"n_entry": 10}, {"n_entry": 30}]
    assert [row["is_baseline"] for row in rows] == [True, False, False]
    assert [row["rank"] for row in rows] == [2, 3, 1]
    assert rows[0]["metrics"]["sharpe"] == 0.5 and rows[0]["delta_vs_baseline"]["sharpe"] == 0.0
    assert rows[2]["delta_vs_baseline"]["sharpe"] == pytest.approx(0.1)
    assert archive["recommendation"]["params"] == {"n_entry": 30}
    assert archive["recommendation"]["is_baseline"] is False
    assert archive["baseline"]["metrics"]["sharpe"] == 0.5
    assert len(calls) == 5
    assert archive["validation_summary"]["beats_baseline"] is True
    assert len(archive["validation"]) == 2
    validation_selected = next(row for row in archive["validation"] if row["index"] == 2)
    assert validation_selected["metrics"]["sharpe"] == pytest.approx(1.21)
    assert validation_selected["vs_baseline"]["sharpe"] == pytest.approx(0.01)
    assert any(msg.get("stage") == "validation" for msg in progress)

    # 取消事件在运行前已置位时不启动任何候选
    cancelled = threading.Event()
    cancelled.set()
    assert backtest_jobs._run_strategy_batch_job(job["config"], lambda _msg: None, cancelled) == {
        "error": "cancelled"}

    # 成功任务落盘基线后，排名可直接读取
    backtest_jobs._record_mcp_research_baselines(store, job, job["config"], archive)
    ranked = admission.ranking(subject="agent", start="2025-12-16", end="2026-12-16")
    assert ranked["baseline_missing"] == []
    assert ranked["items"][0]["metrics"]["sharpe"] == 0.5
    assert ranked["items"][0]["baseline_job_id"] == job["id"]


def test_preflight_rejects_blocked_strategy_and_counts_only_candidates_for_top_k(tmp_path):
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
            "candidates": [{"n_entry": 10}],
        })

    admission, _ = _admission(store, tmp_path)
    with pytest.raises(ValueError, match="validation.top_k 不能超过候选数量 1"):
        admission.preflight(subject="agent", request={
            "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
            "candidates": [{"n_entry": 10}], "include_baseline": True,
            "validation": {"start": "2024-01-01", "end": "2024-06-30", "top_k": 2},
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


def test_batch_validation_always_runs_top_candidate_even_when_baseline_ranks_first(tmp_path, monkeypatch):
    import threading

    from app.api import backtest_jobs

    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    request = {
        "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
        "candidates": [{"n_entry": 10}, {"n_entry": 30}],
        "include_baseline": True,
        "validation": {"start": "2024-01-01", "end": "2024-12-31", "top_k": 1},
    }
    plan_id, _ = admission.preflight(subject="agent", request=request)
    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="baseline-first")
    calls = []

    def fake_run(task, progress_cb=None, cancel_event=None):
        cfg = task["config"]
        params = cfg.get("params") or {}
        n = params.get("n_entry", 20)
        validation = cfg["start"] == "2024-01-01"
        calls.append((n, cfg["start"], cfg["end"]))
        # 基线在主区间排名第一；复核里候选 10 优于基线。
        sharpe = (2.0 if n == 10 else 1.0) if validation else (2.0 if n == 20 else 1.0 - n / 100)
        return {
            "run_id": f"r{n}", "config": cfg,
            "stats": {"total_return": sharpe / 10, "annual_return": sharpe / 5,
                      "sharpe": sharpe, "max_drawdown": -0.1, "win_rate": 0.5,
                      "n_trades": 6, "n_days": 20},
            "equity_curve": [], "drawdown_curve": [], "trades": [], "per_symbol_stats": [],
            "strategy_info": {"id": "demo_strategy"}, "elapsed_ms": 10,
            "evidence": {"run_id": f"r{n}", "config_sha256": "c" * 64},
        }

    monkeypatch.setattr("app.backtest.worker.run_worker_task", fake_run)
    progress = []
    archive = backtest_jobs._run_strategy_batch_job(job["config"], progress.append, threading.Event())
    assert archive["recommendation"]["is_baseline"] is True
    assert len(calls) == 5
    assert len(archive["validation"]) == 2
    assert {row["is_baseline"] for row in archive["validation"]} == {True, False}
    assert any(msg.get("stage") == "validation" and msg.get("total") == 2 for msg in progress)
    assert archive["validation_summary"]["selected_status"] == "succeeded"
    assert archive["validation_summary"]["beats_baseline"] is False


def test_batch_validation_runs_baseline_even_when_main_baseline_failed(tmp_path, monkeypatch):
    import threading

    from app.api import backtest_jobs

    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    request = {
        "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
        "candidates": [{"n_entry": 10}], "include_baseline": True,
        "validation": {"start": "2024-01-01", "end": "2024-12-31", "top_k": 1},
    }
    plan_id, _ = admission.preflight(subject="agent", request=request)
    job = admission.submit(subject="agent", plan_id=plan_id, idempotency_key="baseline-main-failed")
    calls = []

    def fake_run(task, progress_cb=None, cancel_event=None):
        cfg = task["config"]
        params = cfg.get("params") or {}
        n = params.get("n_entry", 20)
        validation = cfg["start"] == "2024-01-01"
        calls.append((n, cfg["start"]))
        if not validation and n == 20:
            return {"error": "在指定区间内未产生买入信号"}
        sharpe = (0.8 if n == 20 else 1.2) if validation else 2.0
        return {
            "run_id": f"r{n}", "config": cfg,
            "stats": {"total_return": sharpe / 10, "annual_return": sharpe / 5,
                      "sharpe": sharpe, "max_drawdown": -0.1, "win_rate": 0.5,
                      "n_trades": 6, "n_days": 20},
            "equity_curve": [], "drawdown_curve": [], "trades": [], "per_symbol_stats": [],
            "strategy_info": {"id": "demo_strategy"}, "elapsed_ms": 10,
            "evidence": {"run_id": f"r{n}", "config_sha256": "c" * 64},
        }

    monkeypatch.setattr("app.backtest.worker.run_worker_task", fake_run)
    progress = []
    archive = backtest_jobs._run_strategy_batch_job(job["config"], progress.append, threading.Event())
    assert archive["recommendation"]["index"] == 1
    assert archive["baseline"]["status"] == "failed"
    assert len(calls) == 4  # 主区间 基线+候选 2 次；复核 候选+基线 2 次
    assert archive["validation_summary"]["selected_status"] == "succeeded"
    assert archive["validation_summary"]["beats_baseline"] is True
    validation_rows = archive["validation"]
    assert len(validation_rows) == 2
    assert {row["is_baseline"] for row in validation_rows} == {True, False}
    baseline_val = next(row for row in validation_rows if row["is_baseline"])
    assert baseline_val["status"] == "succeeded"
    assert baseline_val["vs_main"] is None
    assert baseline_val["vs_baseline"] and set(baseline_val["vs_baseline"].values()) == {0.0}
    assert any(msg.get("stage") == "validation" and msg.get("total") == 2 for msg in progress)


def test_batch_result_sections_and_summary_recommendation(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, state = _admission(store, tmp_path)
    tasks = ResearchTasks(store, tmp_path, admission=_LegacyAdmission(), backtest_admission=admission,
                          runner_ready=lambda: True,
                          discover_inputs=lambda subject, kind: iter(()))
    app = FastAPI()
    app.include_router(make_research_router(tasks, lambda _: "127.0.0.1"))
    _, token = api_tokens.issue_research_token(tmp_path, "agent", SCOPES)
    prefix = "/api/research/v1"
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
        plan = client.post(f"{prefix}/preflight", json={
            "strategy_id": "demo_strategy", "start": "2025-12-16", "end": "2026-12-16",
            "candidates": [{"n_entry": 10}, {"n_entry": 30}],
        }).json()
        job = client.post(f"{prefix}/tasks", json={"plan_id": plan["plan_id"],
                                                    "idempotency_key": "batch-result"}).json()
        archive = _sample_result()
        archive.update({
            "batch": True, "objective": "sharpe",
            "candidates": [
                {"index": 0, "params": None, "is_baseline": True, "status": "succeeded",
                 "metrics": {"sharpe": 1.0}, "delta_vs_baseline": {"sharpe": 0.0}, "rank": 2, "error": None},
                {"index": 1, "params": {"n_entry": 30}, "is_baseline": False, "status": "succeeded",
                 "metrics": {"sharpe": 1.5}, "delta_vs_baseline": {"sharpe": 0.5}, "rank": 1, "error": None},
            ],
            "baseline": {"index": 0, "params": None, "status": "succeeded",
                         "metrics": {"sharpe": 1.0}, "rank": 2},
            "recommendation": {"index": 1, "params": {"n_entry": 30}, "is_baseline": False,
                               "objective": "sharpe", "score": 1.5, "rank": 1,
                               "metrics": {"sharpe": 1.5}, "delta_vs_baseline": {"sharpe": 0.5},
                               "validation": {"beats_baseline": True}},
            "validation": [
                {"index": 1, "params": {"n_entry": 30}, "is_baseline": False,
                 "status": "succeeded", "metrics": {"sharpe": 1.4},
                 "vs_baseline": {"sharpe": 0.2}, "vs_main": {"sharpe": -0.1}, "error": None},
            ],
            "validation_summary": {"beats_baseline": True},
        })
        result_path = store.write_result(job["id"], archive)
        with store.transaction(job["id"]) as row:
            row.update(state="succeeded", result_path=result_path, finished_at=now())

        summary = client.get(f"{prefix}/tasks/{job['id']}/result").json()
        assert summary["batch"] is True and summary["objective"] == "sharpe"
        assert summary["recommendation"]["params"] == {"n_entry": 30}
        assert summary["candidates_count"] == 2
        assert summary["validation_summary"] == {"beats_baseline": True}
        candidates = client.get(f"{prefix}/tasks/{job['id']}/result?section=candidates&limit=1").json()
        assert candidates["total"] == 2 and candidates["next_offset"] == 1
        assert candidates["items"][0]["params"] is None and candidates["items"][0]["is_baseline"] is True
        validation = client.get(f"{prefix}/tasks/{job['id']}/result?section=validation").json()
        assert validation["total"] == 1 and validation["items"][0]["vs_baseline"]["sharpe"] == 0.2
        assert client.get(f"{prefix}/tasks/{job['id']}/result?section=candidates&limit=1001").status_code == 422


def test_failed_task_exposes_sanitized_error_in_status_and_result(tmp_path):
    store = BacktestJobStore(tmp_path)
    admission, _ = _admission(store, tmp_path)
    tasks = ResearchTasks(store, tmp_path, admission=_LegacyAdmission(), backtest_admission=admission,
                          runner_ready=lambda: True, discover_inputs=lambda subject, kind: iter(()))
    app = FastAPI()
    app.include_router(make_research_router(tasks, lambda _: "127.0.0.1"))
    _, token = api_tokens.issue_research_token(tmp_path, "agent", SCOPES)
    prefix = "/api/research/v1"
    with TestClient(app, headers={"Authorization": f"Bearer {token}"}) as client:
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
