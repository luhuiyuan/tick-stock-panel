"""回测任务池列表：活跃优先排序 + 分页 + 过滤后总数。"""
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import backtest_jobs as jobs
from app.services.backtest_job_store import BacktestJobStore


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "_store", None)
    monkeypatch.setattr(jobs.settings, "data_dir", tmp_path)
    monkeypatch.setattr(jobs, "_owner_started", True, raising=False)
    app = FastAPI()
    app.include_router(jobs.router)
    return TestClient(app), tmp_path


def _seed(data_dir, rows):
    """rows: [(state, created_at, strategy_id)]，按下标写入固定创建时间。"""
    store = BacktestJobStore(data_dir)
    ids = []
    for index, (state, created, strategy_id) in enumerate(rows):
        job = store.create(
            request_key=f"key-{index}",
            kind="strategy",
            config={"strategy_id": strategy_id, "start": "2025-01-01", "end": "2025-06-01"},
        )
        with store.connection() as conn:
            conn.execute(
                "UPDATE jobs SET state=?, created_at=? WHERE id=?",
                (state, created, job["id"]),
            )
        ids.append(job["id"])
    return ids


def test_list_puts_running_then_queued_first(client):
    http, data_dir = client
    _seed(data_dir, [
        ("succeeded", "2026-01-05T00:00:00", "a"),
        ("queued", "2026-01-02T00:00:00", "b"),
        ("failed", "2026-01-04T00:00:00", "c"),
        ("running", "2026-01-01T00:00:00", "d"),
        ("queued", "2026-01-03T00:00:00", "e"),
    ])

    body = http.get("/api/backtest-jobs/list", params={"kind": "strategy"}).json()

    assert body["total"] == 5
    # 活跃组内按创建时间倒序（01-03 在 01-02 前），非活跃组同为倒序（01-05 在 01-04 前）
    assert [j["status"] for j in body["jobs"]] == ["running", "queued", "queued", "succeeded", "failed"]


def test_list_paginates_without_overlap(client):
    http, data_dir = client
    _seed(data_dir, [
        ("running", "2026-01-01T00:00:00", "a"),
        ("queued", "2026-01-02T00:00:00", "b"),
        ("succeeded", "2026-01-03T00:00:00", "c"),
        ("succeeded", "2026-01-04T00:00:00", "d"),
        ("failed", "2026-01-05T00:00:00", "e"),
    ])

    first = http.get("/api/backtest-jobs/list", params={"kind": "strategy", "limit": 2, "offset": 0}).json()
    second = http.get("/api/backtest-jobs/list", params={"kind": "strategy", "limit": 2, "offset": 2}).json()
    third = http.get("/api/backtest-jobs/list", params={"kind": "strategy", "limit": 2, "offset": 4}).json()

    assert first["total"] == second["total"] == third["total"] == 5
    assert len(first["jobs"]) == 2 and len(second["jobs"]) == 2 and len(third["jobs"]) == 1
    seen = [j["job_id"] for j in first["jobs"] + second["jobs"] + third["jobs"]]
    assert len(seen) == len(set(seen)) == 5


def test_total_reflects_strategy_filter(client):
    http, data_dir = client
    _seed(data_dir, [
        ("succeeded", "2026-01-01T00:00:00", "turtle_channel"),
        ("succeeded", "2026-01-02T00:00:00", "momentum"),
        ("succeeded", "2026-01-03T00:00:00", "turtle_breakout"),
    ])

    body = http.get("/api/backtest-jobs/list", params={"kind": "strategy", "strategy": "turtle"}).json()

    assert body["total"] == 2
    assert len(body["jobs"]) == 2


def test_failed_job_exposes_error_message(client):
    http, data_dir = client
    store = BacktestJobStore(data_dir)
    job = store.create(request_key="boom", kind="strategy", config={"strategy_id": "x"})
    with store.connection() as conn:
        conn.execute(
            "UPDATE jobs SET state='failed', error=? WHERE id=?",
            ("回测任务内存超过上限 4.0GiB", job["id"]),
        )

    row = http.get("/api/backtest-jobs/list", params={"kind": "strategy"}).json()["jobs"][0]

    assert row["status"] == "failed"
    assert row["error"] == "回测任务内存超过上限 4.0GiB"


class _FakeEngine:
    """最小策略注册表：只提供 id → 中文名的映射。"""

    def list_strategies(self, *, include_research: bool = False):
        return [{"id": "turtle_channel", "name": "海龟通道"}]


def _seed_signal(data_dir, rows):
    """rows: [(signal_id, name)]；信号任务不走 create() 的 kind 白名单。"""
    import json
    import uuid

    store = BacktestJobStore(data_dir)
    for signal_id, name in rows:
        with store.connection() as conn:
            conn.execute(
                "INSERT INTO jobs (id, request_key, kind, state, config, progress, created_at) "
                "VALUES (?,?,?,'succeeded',?,'[]','2026-01-01T00:00:00')",
                (uuid.uuid4().hex[:20], f"sig-{signal_id}", "signal_assessment",
                 json.dumps({"signal_id": signal_id, "name": name}, ensure_ascii=False)),
            )


def test_search_matches_signal_id_and_chinese_name(client):
    http, data_dir = client
    _seed_signal(data_dir, [("tb_two_board", "两连板"), ("volume_surge", "成交量激增")])

    by_name = http.get("/api/backtest-jobs/list",
                       params={"kind": "signal_assessment", "strategy": "两连板"}).json()
    by_id = http.get("/api/backtest-jobs/list",
                     params={"kind": "signal_assessment", "strategy": "tb_two"}).json()

    for body in (by_name, by_id):
        assert body["total"] == 1
        assert body["jobs"][0]["name"] == "两连板"
        assert body["jobs"][0]["strategy_id"] == "tb_two_board"


def test_search_matches_strategy_chinese_name(client):
    http, data_dir = client
    http.app.state.strategy_engine = _FakeEngine()
    _seed(data_dir, [
        ("succeeded", "2026-01-01T00:00:00", "turtle_channel"),
        ("succeeded", "2026-01-02T00:00:00", "momentum"),
    ])

    body = http.get("/api/backtest-jobs/list", params={"kind": "strategy", "strategy": "海龟"}).json()

    assert body["total"] == 1
    assert body["jobs"][0]["name"] == "海龟通道"
    assert body["jobs"][0]["strategy_id"] == "turtle_channel"


def test_signal_job_window_comes_from_baseline_calendar(client):
    http, data_dir = client
    import json
    import uuid

    store = BacktestJobStore(data_dir)
    config = {
        "signal_id": "boll_breakdown_lower",
        "name": "跌破布林下轨",
        "baseline": {"calendar": ["2025-09-01", "2025-09-02", "2025-12-07"]},
    }
    with store.connection() as conn:
        conn.execute(
            "INSERT INTO jobs (id, request_key, kind, state, config, progress, created_at) "
            "VALUES (?,?,?,'succeeded',?,'[]','2026-01-01T00:00:00')",
            (uuid.uuid4().hex[:20], "sig-window", "signal_assessment",
             json.dumps(config, ensure_ascii=False)),
        )

    row = http.get("/api/backtest-jobs/list", params={"kind": "signal_assessment"}).json()["jobs"][0]

    assert row["start"] == "2025-09-01"
    assert row["end"] == "2025-12-07"


def test_date_filter_matches_signal_baseline_window(client):
    http, data_dir = client
    import json
    import uuid

    store = BacktestJobStore(data_dir)
    for key, calendar in (
        ("sig-old", ["2024-01-02", "2024-06-28"]),
        ("sig-new", ["2025-09-01", "2025-12-07"]),
    ):
        with store.connection() as conn:
            conn.execute(
                "INSERT INTO jobs (id, request_key, kind, state, config, progress, created_at) "
                "VALUES (?,?,?,'succeeded',?,'[]','2026-01-01T00:00:00')",
                (uuid.uuid4().hex[:20], key, "signal_assessment",
                 json.dumps({"signal_id": key, "name": key, "baseline": {"calendar": calendar}})),
            )

    body = http.get("/api/backtest-jobs/list",
                    params={"kind": "signal_assessment", "date_from": "2025-01-01"}).json()

    assert body["total"] == 1
    assert body["jobs"][0]["strategy_id"] == "sig-new"



def test_strategy_tab_includes_mcp_research_with_page_actions(client, monkeypatch):
    http, data_dir = client
    monkeypatch.setattr(jobs, "admit_request", lambda request, cookie: None)
    monkeypatch.setattr(jobs, "_daily_data_revisions", lambda: {})
    store = BacktestJobStore(data_dir)
    job = store.create(
        request_key="agent-research:abc",
        kind="mcp_research",
        config={
            "mode": "strategy_backtest",
            "subject": "research_subject_a",
            "plan_id": "0" * 32,
            "strategy_id": "weekly_breakout_zhaoyi",
            "request": {"strategy_id": "weekly_breakout_zhaoyi",
                        "start": "2026-04-01", "end": "2026-06-30",
                        "params": {"entry_weeks": 5}},
            "backtest": {"strategy_id": "weekly_breakout_zhaoyi",
                         "start": "2026-04-01", "end": "2026-06-30"},
        },
    )
    wrote = store.write_result(job["id"], {"stats": {"total_return": 0.2}, "config": {"strategy_id": "weekly_breakout_zhaoyi"}})
    with store.connection() as conn:
        conn.execute(
            "UPDATE jobs SET state='succeeded', duration_ms=75752, "
            "result_path=?, created_at='2026-12-16T08:20:00' WHERE id=?",
            (wrote, job["id"]),
        )
    _seed(data_dir, [("succeeded", "2026-12-16T08:10:00", "momentum")])

    # 策略回测 tab 与普通策略回测同表，并标注 mcp_research
    listed = http.get("/api/backtest-jobs/list", params={"kind": "strategy"}).json()
    assert listed["total"] == 2
    by_id = {row["job_id"]: row for row in listed["jobs"]}
    row = by_id[job["id"]]
    assert row["kind"] == "mcp_research"
    assert row["status"] == "succeeded"
    assert row["duration_ms"] == 75752
    assert row["start"] == "2026-04-01" and row["end"] == "2026-06-30"
    assert row["strategy_id"] == "weekly_breakout_zhaoyi"
    assert row["research"] is True
    assert row["has_result"] is True

    # 不带 kind 的默认列表仍不混入研究回测任务
    assert http.get("/api/backtest-jobs/list").json()["total"] == 1

    # 页面按钮可用了：查看结果（详情 + 结果快照）
    detail = http.get(f"/api/backtest-jobs/{job['id']}")
    assert detail.status_code == 200
    assert detail.json()["kind"] == "mcp_research"
    result = http.get(f"/api/backtest-jobs/{job['id']}/result")
    assert result.status_code == 200
    assert result.json()["stats"]["total_return"] == 0.2

    # 重跑：用冻结的回测配置生成普通策略回测任务
    retried = http.post(f"/api/backtest-jobs/{job['id']}/retry")
    assert retried.status_code == 200
    new_id = retried.json()["job_id"]
    assert store.get(new_id)["kind"] == "strategy"
    assert store.get(new_id)["config"]["strategy_id"] == "weekly_breakout_zhaoyi"

    # 取消：排队中的研究回测任务可取消
    queued = store.create(request_key="agent-research:cancel", kind="mcp_research",
                          config={"subject": "s", "request": {"start": "2026-01-01", "end": "2026-02-01"}})
    cancelled = http.post(f"/api/backtest-jobs/{queued['id']}/cancel")
    assert cancelled.status_code == 200 and cancelled.json()["ok"] is True
    assert store.get(queued["id"])["state"] == "cancelled"

    # 删除
    deleted = http.delete(f"/api/backtest-jobs/{job['id']}")
    assert deleted.status_code == 200 and deleted.json()["ok"] is True
    assert store.get(job["id"]) is None


def test_batch_cancel_and_delete_report_per_job_results(client):
    http, data_dir = client
    store = BacktestJobStore(data_dir)
    queued = store.create(request_key="batch-q", kind="strategy", config={"strategy_id": "a"})
    running = store.create(request_key="batch-r", kind="strategy", config={"strategy_id": "b"})
    done = store.create(request_key="batch-d", kind="strategy", config={"strategy_id": "c"})
    research = store.create(request_key="confirmed-research:batch", kind="strategy", config={"strategy_id": "d"})
    with store.connection() as conn:
        conn.execute("UPDATE jobs SET state='running' WHERE id=?", (running["id"],))
        conn.execute("UPDATE jobs SET state='succeeded' WHERE id IN (?,?)", (done["id"], research["id"]))

    cancel = http.post("/api/backtest-jobs/batch/cancel", json={
        "job_ids": [queued["id"], running["id"], done["id"], "missing", queued["id"]],
    })
    assert cancel.status_code == 200
    body = cancel.json()
    assert body["succeeded"] == 2 and body["failed"] == 2
    by_id = {item["job_id"]: item for item in body["results"]}
    assert len(body["results"]) == 4  # 重复 id 去重
    assert by_id[queued["id"]]["ok"] is True
    assert by_id[running["id"]]["ok"] is True
    assert by_id[done["id"]]["message"] == "任务不在运行状态"
    assert by_id["missing"]["message"] == "任务不存在"
    assert store.get(queued["id"])["state"] == "cancelled"
    assert store.get(running["id"])["state"] == "cancelling"

    delete = http.post("/api/backtest-jobs/batch/delete", json={
        "job_ids": [queued["id"], running["id"], done["id"], research["id"], "missing"],
    })
    assert delete.status_code == 200
    body = delete.json()
    assert body["succeeded"] == 2 and body["failed"] == 3
    by_id = {item["job_id"]: item for item in body["results"]}
    assert by_id[queued["id"]]["ok"] is True and store.get(queued["id"]) is None
    assert by_id[done["id"]]["ok"] is True and store.get(done["id"]) is None
    assert by_id[running["id"]]["message"] == "运行中的任务无法删除, 请先取消"
    assert by_id[research["id"]]["message"] == "研究任务是版本证据，不能从普通任务池删除"
    assert by_id["missing"]["message"] == "任务不存在"
    assert store.get(research["id"]) is not None


def test_batch_jobs_reject_too_many_ids(client):
    http, _ = client
    resp = http.post("/api/backtest-jobs/batch/delete", json={"job_ids": [f"id-{i}" for i in range(501)]})
    assert resp.status_code == 400


def test_list_exposes_mcp_research_parameter_summary(client):
    http, data_dir = client
    store = BacktestJobStore(data_dir)
    research_job = store.create(
        request_key="research-single",
        kind="mcp_research",
        config={
            "strategy_id": "weekly_breakout_zhaoyi",
            "request": {
                "strategy_id": "weekly_breakout_zhaoyi",
                "start": "2025-12-18", "end": "2026-12-17",
                "params": {"entry_weeks": 3, "exit_weeks": 2, "month_ma": 12},
                "overrides": {"cooldown_loss_streak": None},
            },
        },
    )
    baseline_job = store.create(
        request_key="research-baseline",
        kind="mcp_research",
        config={
            "strategy_id": "weekly_breakout_zhaoyi",
            "request": {
                "strategy_id": "weekly_breakout_zhaoyi",
                "start": "2025-12-18", "end": "2026-12-17",
                "params": None,
            },
        },
    )

    jobs = {row["job_id"]: row for row in http.get("/api/backtest-jobs/list", params={"kind": "mcp_research"}).json()["jobs"]}

    summary = jobs[research_job["id"]]["parameter_summary"]
    assert summary["params"] == {"entry_weeks": 3, "exit_weeks": 2, "month_ma": 12}
    assert summary["overrides"] == {"cooldown_loss_streak": None}
    assert set(summary) == {"params", "overrides"}
    baseline = jobs[baseline_job["id"]]["parameter_summary"]
    assert baseline == {"params": None, "overrides": None}


def test_list_exposes_strategy_params_only_when_overridden(client):
    http, data_dir = client
    store = BacktestJobStore(data_dir)
    custom = store.create(
        request_key="strategy-params",
        kind="strategy",
        config={"strategy_id": "weekly_breakout_zhaoyi", "start": "2025-01-01", "end": "2025-06-01",
                "params": {"entry_weeks": 3}, "overrides": {"cooldown_loss_streak": None}},
    )
    store.create(
        request_key="strategy-default",
        kind="strategy",
        config={"strategy_id": "weekly_breakout_zhaoyi", "start": "2025-01-01", "end": "2025-06-01"},
    )

    rows = {row["job_id"]: row for row in http.get("/api/backtest-jobs/list", params={"kind": "strategy"}).json()["jobs"]}
    assert rows[custom["id"]]["parameter_summary"]["params"] == {"entry_weeks": 3}
    assert rows[custom["id"]]["parameter_summary"]["overrides"] == {"cooldown_loss_streak": None}
    default_rows = [row for jid, row in rows.items() if jid != custom["id"]]
    assert default_rows and "parameter_summary" not in default_rows[0]


def test_list_reports_actual_status_counts_and_ignores_status_filter(client):
    http, data_dir = client
    _seed(data_dir, [
        ("succeeded", "2026-01-01T00:00:00", "a"),
        ("succeeded", "2026-01-02T00:00:00", "b"),
        ("queued", "2026-01-03T00:00:00", "c"),
        ("running", "2026-01-04T00:00:00", "d"),
        ("failed", "2026-01-05T00:00:00", "e"),
    ])

    body = http.get("/api/backtest-jobs/list", params={"kind": "strategy"}).json()
    assert body["stats"] == {
        "queued": 1, "running": 1, "cancelling": 0, "succeeded": 2,
        "failed": 1, "cancelled": 0, "interrupted": 0, "total": 5,
    }

    filtered = http.get("/api/backtest-jobs/list",
                        params={"kind": "strategy", "status": "queued"}).json()
    assert filtered["total"] == 1 and len(filtered["jobs"]) == 1
    # 状态筛选只影响列表，统计仍覆盖当前 tab 全量
    assert filtered["stats"]["queued"] == 1
    assert filtered["stats"]["succeeded"] == 2
    assert filtered["stats"]["total"] == 5


def test_list_exposes_local_executor_by_default(client):
    http, data_dir = client
    _seed(data_dir, [("running", "2026-01-01T00:00:00", "a")])

    row = http.get("/api/backtest-jobs/list", params={"kind": "strategy"}).json()["jobs"][0]

    assert row["executor"]["type"] == "local"
    assert row["executor"]["worker_name"] is None


def test_list_exposes_remote_worker_and_pending_executor(client):
    from datetime import UTC, datetime, timedelta

    http, data_dir = client
    store = BacktestJobStore(data_dir)
    cfg = {"strategy_id": "s", "start": "2025-01-01", "end": "2025-05-01"}
    remote_job = store.create(request_key="remote-1", kind="strategy", config=cfg,
                              dispatch="remote")
    pending_job = store.create(request_key="remote-2", kind="strategy", config=cfg,
                               dispatch="remote")
    node = store.create_worker_node(
        name="DESKTOP-CCCIA5B", token_hash="hash", app_version="0.5.3",
        protocol_version="1", platform="Windows 10", machine_key="a" * 64,
    )
    store.approve_worker_node(node["id"])
    now = datetime.now(UTC).isoformat().replace("+00:00", "+00:00")
    with store.connection() as conn:
        conn.execute(
            "UPDATE jobs SET state='running', started_at=?, worker_id=?, worker_heartbeat_at=?, "
            "worker_lease_until=? WHERE id=?",
            (now, node["id"], now, (datetime.now(UTC) + timedelta(seconds=90)).isoformat(), remote_job["id"]),
        )
        conn.execute("UPDATE worker_nodes SET last_seen_at=? WHERE id=?", (now, node["id"]))

    rows = http.get("/api/backtest-jobs/list", params={"kind": "strategy"}).json()["jobs"]
    by_id = {row["job_id"]: row for row in rows}

    remote = by_id[remote_job["id"]]["executor"]
    assert remote["type"] == "remote"
    assert remote["worker_name"] == "DESKTOP-CCCIA5B"
    assert remote["worker_id"] == node["id"]
    assert remote["machine_fingerprint"] == "a" * 12
    assert remote["online"] is True and remote["claimed_at"] == now

    pending = by_id[pending_job["id"]]["executor"]
    assert pending["type"] == "pending"
    assert pending["worker_name"] is None

    # 节点离线后，已完成任务仍保留当时的执行 worker，仅 online 变 false
    old = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    with store.connection() as conn:
        conn.execute("UPDATE jobs SET state='succeeded', finished_at=? WHERE id=?", (now, remote_job["id"]))
        conn.execute("UPDATE worker_nodes SET last_seen_at=? WHERE id=?", (old, node["id"]))
    rows = http.get("/api/backtest-jobs/list", params={"kind": "strategy"}).json()["jobs"]
    done = next(row for row in rows if row["job_id"] == remote_job["id"])["executor"]
    assert done["type"] == "remote" and done["worker_name"] == "DESKTOP-CCCIA5B"
    assert done["online"] is False
