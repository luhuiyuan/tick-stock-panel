from __future__ import annotations

import gzip
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import backtest_jobs, workers as workers_api
from app.config import settings
from app.services import worker_runtime
from app.services.backtest_job_store import BacktestJobStore
from app.services.worker_data_sync import build_manifest, build_worker_url


def _store(tmp_path) -> BacktestJobStore:
    return BacktestJobStore(tmp_path)


def test_remote_task_excluded_from_local_queue_and_recovery(tmp_path):
    store = _store(tmp_path)
    node = store.create_worker_node(name="pc", token_hash="h", app_version="1", protocol_version="1", platform="linux")
    store.approve_worker_node(node["id"])
    remote = store.create(
        request_key="remote-1", kind="strategy", config={"strategy_id": "s", "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={}, dispatch="remote",
    )
    local = store.create(
        request_key="local-1", kind="strategy", config={"strategy_id": "s", "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={},
    )
    assert store.next_queued()["id"] == local["id"]
    # 模拟云端启动恢复：远程任务不应被标为 interrupted
    store.recover_interrupted()
    assert store.get(remote["id"])["state"] == "queued"


def test_worker_claim_heartbeat_upload_and_idempotency(tmp_path):
    store = _store(tmp_path)
    node = store.create_worker_node(name="pc", token_hash="h", app_version="1", protocol_version="1", platform="linux")
    job = store.create(
        request_key="remote-2", kind="strategy",
        config={"strategy_id": "s", "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={}, dispatch="remote",
    )
    assert store.claim_worker_task(node_id=node["id"]) is None  # pending
    store.approve_worker_node(node["id"])
    # 不再绑定任务提交时的数据版本：节点同步完成后可用新版本领取并执行
    claimed = store.claim_worker_task(node_id=node["id"])
    assert claimed["id"] == job["id"] and claimed["state"] == "running"
    assert store.claim_worker_task(node_id=node["id"]) is None  # single task
    hb = store.heartbeat_worker(
        node["id"], app_version="1", protocol_version="1", platform="linux",
        data_revision="rev2", running_job_id=job["id"], progress=[{"stage": "loaded"}],
        activity="running_job", activity_progress={"phase": "running", "current": 1, "total": 10, "percent": 10.0},
    )
    assert hb == {"task_valid": True, "cancel": False}
    node_row = store.get_worker_node(node["id"])
    assert node_row["activity"] == "running_job"
    assert json.loads(node_row["activity_progress"])["percent"] == 10.0
    assert store.get_worker_task_for_upload(job["id"], node["id"]) is not None
    assert store.get_worker_task_for_upload(job["id"], node["id"]) is not None
    done = store.complete_worker_task(
        job["id"], node["id"], result_path="r.json.gz", metrics={"sharpe": 1.2},
        state="succeeded", data_revision="actual-run-rev",
    )
    assert done["state"] == "succeeded"
    again = store.complete_worker_task(job["id"], node["id"], result_path="r.json.gz", metrics={}, state="succeeded")
    assert again["_idempotent"] is True
    jobs, total = store.list_worker_tasks(node["id"])
    assert total == 1 and jobs[0]["id"] == job["id"]


def test_worker_instance_restart_interrupts_running_job_instead_of_requeue(tmp_path):
    store = _store(tmp_path)
    node = store.create_worker_node(
        name="pc", token_hash="h-restart", app_version="1", protocol_version="1", platform="linux",
    )
    store.approve_worker_node(node["id"])
    job = store.create(
        request_key="remote-restart", kind="strategy",
        config={"strategy_id": "s", "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={}, dispatch="remote",
    )
    idle = store.heartbeat_worker(
        node["id"], app_version="1", protocol_version="1", platform="linux",
        data_revision="rev", activity="idle", instance_id="instance-a",
    )
    assert idle == {"task_valid": True, "cancel": False}
    claimed = store.claim_worker_task(node_id=node["id"])
    assert claimed["id"] == job["id"]

    # 新进程启动后的空闲心跳立即中断旧进程遗留任务，而不是重新排队。
    restarted = store.heartbeat_worker(
        node["id"], app_version="1", protocol_version="1", platform="linux",
        data_revision="rev", activity="idle", instance_id="instance-b",
    )
    assert restarted["task_valid"] is True
    interrupted = store.get(job["id"])
    assert interrupted["state"] == "interrupted"
    assert "重启" in interrupted["error"]
    assert interrupted["worker_id"] is None
    assert store.claim_worker_task(node_id=node["id"]) is None

    # 旧进程延迟到达的任务心跳不能覆盖新实例，也不能误伤新实例。
    stale = store.heartbeat_worker(
        node["id"], app_version="1", protocol_version="1", platform="linux",
        data_revision="rev", running_job_id=job["id"], activity="running_job",
        instance_id="instance-a",
    )
    assert stale["task_valid"] is False and stale["cancel"] is False
    assert store.get_worker_node(node["id"])["instance_id"] == "instance-b"


def test_expired_worker_lease_interrupts_instead_of_requeue(tmp_path):
    store = _store(tmp_path)
    node = store.create_worker_node(
        name="pc", token_hash="h-expire", app_version="1", protocol_version="1", platform="linux",
    )
    store.approve_worker_node(node["id"])
    job = store.create(
        request_key="remote-expire", kind="strategy",
        config={"strategy_id": "s", "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={}, dispatch="remote",
    )
    assert store.claim_worker_task(node_id=node["id"])["id"] == job["id"]
    with store.connection() as conn:
        conn.execute(
            "UPDATE jobs SET worker_lease_until='2000-01-01T00:00:00+00:00' WHERE id=?",
            (job["id"],),
        )
        conn.commit()

    assert store.expire_worker_leases() == 1
    interrupted = store.get(job["id"])
    assert interrupted["state"] == "interrupted"
    assert "心跳超时" in interrupted["error"]
    assert interrupted["worker_id"] is None
    assert store.claim_worker_task(node_id=node["id"]) is None


def test_heartbeat_api_returns_cancel_and_task_valid(client):
    reg = client.post("/api/workers/register", json={
        "name": "desktop", "app_version": "1", "protocol_version": "1", "platform": "linux",
    }).json()
    headers = {"Authorization": f"Bearer {reg['token']}"}
    client.post(f"/api/backtest-workers/nodes/{reg['node_id']}/approve")
    store = workers_api.get_store()
    job = store.create(
        request_key="remote-cancel-api", kind="strategy",
        config={"strategy_id": "s", "symbols": None, "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={}, dispatch="remote",
    )
    claim = client.post("/api/workers/tasks/claim", headers=headers, json={})
    assert claim.status_code == 200 and claim.json()["id"] == job["id"]
    hb = client.post("/api/workers/heartbeat", headers=headers, json={
        "app_version": "1", "protocol_version": "1", "platform": "linux",
        "running_job_id": job["id"], "instance_id": "instance-http",
    })
    assert hb.status_code == 200
    assert hb.json()["task_valid"] is True and hb.json()["cancel"] is False

    assert store.mark_cancel_requested(job["id"]) is True
    hb = client.post("/api/workers/heartbeat", headers=headers, json={
        "app_version": "1", "protocol_version": "1", "platform": "linux",
        "running_job_id": job["id"], "instance_id": "instance-http",
    })
    assert hb.status_code == 200
    assert hb.json()["task_valid"] is False and hb.json()["cancel"] is True


def test_definition_sync_sends_heartbeat_while_running(tmp_path, monkeypatch):
    import threading
    import time as _time

    started = threading.Event()
    release = threading.Event()
    activities: list[str] = []
    progress_seen: list[dict] = []

    def fake_sync(*, progress_cb=None, **_kwargs):
        progress_cb({
            "phase": "syncing_definitions", "current": 3, "total": 10,
            "percent": 30.0, "detail": "写入策略定义",
        })
        started.set()
        assert release.wait(2)
        return {"revision": "r", "downloaded": 10, "removed": 0, "files": 10}

    def fake_heartbeat(client, data_dir, *, activity, activity_progress=None, **kwargs):
        activities.append(activity)
        progress_seen.append(dict(activity_progress or {}))
        return {}

    monkeypatch.setattr(worker_runtime, "HEARTBEAT_SECONDS", 0.01)
    monkeypatch.setattr(worker_runtime, "sync_worker_definitions", fake_sync)
    monkeypatch.setattr(worker_runtime, "_post_heartbeat", fake_heartbeat)
    worker = threading.Thread(
        target=worker_runtime._sync_definitions_with_heartbeat,
        args=(object(), tmp_path),
        kwargs={"cloud_url": "https://cloud.example", "token": "tok", "sharecode": ""},
    )
    worker.start()
    assert started.wait(1)
    deadline = _time.time() + 2
    while not activities and _time.time() < deadline:
        _time.sleep(0.01)
    release.set()
    worker.join(timeout=2)
    assert activities and set(activities) == {"syncing_definitions"}
    assert any(
        item.get("current") == 3 and item.get("total") == 10
        and item.get("percent") == 30.0
        for item in progress_seen
    )


def test_manifest_and_sync_state(tmp_path):
    data = tmp_path / "data"
    f = data / "kline_daily" / "date=2024-01-02" / "part.parquet"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"abc")
    baseline = data / "backtest_jobs" / "research_baselines" / "local-4c5d.parquet"
    baseline.parent.mkdir(parents=True)
    baseline.write_bytes(b"baseline")
    (data / "backtest_jobs" / "research_baselines" / "local-current.json").write_text("{}", encoding="utf-8")
    m = build_manifest(data)
    assert m["tables"]["kline_daily"]["files"][0]["path"] == "kline_daily/date=2024-01-02/part.parquet"
    assert len(m["revision"]) == 64
    research = m["tables"]["backtest_jobs/research_baselines"]["files"]
    assert [entry["path"] for entry in research] == [
        "backtest_jobs/research_baselines/local-4c5d.parquet",
    ]
    all_paths = {entry["path"] for table in m["tables"].values() for entry in table["files"]}
    assert "backtest_jobs/research_baselines/local-current.json" not in all_paths
    m2 = build_manifest(data)
    assert m2["revision"] == m["revision"]


def test_worker_runtime_mode_persistence(tmp_path):
    worker_runtime.save_runtime_config(mode="worker", cloud_url="https://example.com", data_dir=tmp_path)
    assert worker_runtime.is_worker_mode(tmp_path) is True
    assert worker_runtime.get_runtime_config(tmp_path)["cloud_url"] == "https://example.com"
    with pytest.raises(ValueError):
        worker_runtime.save_runtime_config(mode="worker", cloud_url="", data_dir=tmp_path / "x")


def test_worker_runtime_sharecode_parsing_and_client_url(tmp_path, monkeypatch):
    save = worker_runtime.save_runtime_config(
        mode="worker",
        cloud_url="https://a5ea.app.workbuddy.host/?sharecode=25GWSCIAGJ",
        data_dir=tmp_path / "parsed",
    )
    assert save["cloud_url"] == "https://a5ea.app.workbuddy.host"
    assert save["sharecode"] == "25GWSCIAGJ"
    cfg = worker_runtime.get_runtime_config(tmp_path / "parsed")
    assert cfg["cloud_url"] == "https://a5ea.app.workbuddy.host"
    assert cfg["sharecode"] == "25GWSCIAGJ"
    explicit = worker_runtime.save_runtime_config(
        mode="worker", cloud_url="https://tsp.example.com", sharecode="abc123", data_dir=tmp_path / "explicit",
    )
    assert explicit["sharecode"] == "abc123"
    assert build_worker_url("https://a.app", "/api/workers/heartbeat", "abc123") == (
        "https://a.app/api/workers/heartbeat?sharecode=abc123"
    )
    assert build_worker_url("https://a.app", "/api/workers/tasks/1/result?success=true", "abc123") == (
        "https://a.app/api/workers/tasks/1/result?success=true&sharecode=abc123"
    )
    assert build_worker_url("https://a.app", "/health") == "https://a.app/health"
    assert build_worker_url("https://a.app", "/api/workers/me", "abc123", "tok") == (
        "https://a.app/api/workers/me?sharecode=abc123&worker_token=tok"
    )

    import httpx

    calls = []

    class FakeResp:
        content = b"{}"
        def raise_for_status(self):
            return self
        def json(self):
            return {}

    class FakeHttp:
        def __init__(self, *args, **kwargs):
            pass
        def post(self, url, **kwargs):
            calls.append(("POST", url))
            return FakeResp()
        def get(self, url, **kwargs):
            calls.append(("GET", url))
            return FakeResp()
        def close(self):
            pass

    monkeypatch.setattr(httpx, "Client", FakeHttp)
    client = worker_runtime.WorkerCloudClient("https://a.app", "tok", "abc123")
    client.post("/api/workers/heartbeat", {})
    client.get("/api/workers/tasks/mine?limit=50&offset=0")
    assert calls == [
        ("POST", "https://a.app/api/workers/heartbeat?sharecode=abc123&worker_token=tok"),
        ("GET", "https://a.app/api/workers/tasks/mine?limit=50&offset=0&sharecode=abc123&worker_token=tok"),
    ]


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(workers_api, "_STORE", None)
    monkeypatch.setattr(backtest_jobs, "_store", None)
    monkeypatch.setattr(workers_api, "require_management", lambda request: None)
    workers_api._REGISTER_HITS.clear()
    app = FastAPI()
    app.include_router(workers_api.worker_router)
    app.include_router(workers_api.manage_router)
    app.include_router(workers_api.local_tasks_router)
    app.include_router(backtest_jobs.router)
    return TestClient(app)


def test_summarize_worker_task_progress():
    assert worker_runtime._summarize_progress({"day": 5, "total": 20, "date": "2024-01-05"}) == {
        "phase": "running", "current": 5, "total": 20, "percent": 25.0, "detail": "2024-01-05",
    }
    assert worker_runtime._summarize_progress({"stage": "loading", "message": "加载行情"})["phase"] == "loading"


def test_runtime_api_saves_sharecode(client, tmp_path):
    r = client.put("/api/backtest-workers/runtime", json={
        "mode": "worker",
        "cloud_url": "https://a5ea.app.workbuddy.host/?sharecode=25GWSCIAGJ",
    })
    assert r.status_code == 200
    body = r.json()
    assert body["cloud_url"] == "https://a5ea.app.workbuddy.host"
    assert body["sharecode"] == "25GWSCIAGJ"
    state = client.get("/api/backtest-workers/runtime").json()
    assert state["sharecode"] == "25GWSCIAGJ"


def test_worker_local_proxy_forwards_filters(client, tmp_path, monkeypatch):
    import httpx

    worker_runtime.save_runtime_config(
        mode="worker", cloud_url="https://a.app", sharecode="abc", data_dir=tmp_path,
    )
    creds = tmp_path / "worker" / "credentials.json"
    creds.parent.mkdir(parents=True, exist_ok=True)
    creds.write_text(json.dumps({"token": "tok"}), encoding="utf-8")
    captured = {}

    class FakeResp:
        status_code = 200
        content = b'{"jobs":[],"total":0}'
        headers = {"content-type": "application/json"}

    def fake_get(url, params=None, headers=None, timeout=None):
        captured.update(url=url, params=params, headers=headers)
        return FakeResp()

    monkeypatch.setattr(httpx, "get", fake_get)
    resp = workers_api.proxy_worker_cloud_get(
        "/api/workers/tasks/mine",
        {"limit": 20, "status": "succeeded", "empty": ""},
    )
    assert resp.status_code == 200
    assert captured["url"] == "https://a.app/api/workers/tasks/mine"
    assert captured["params"] == {
        "limit": 20, "status": "succeeded", "sharecode": "abc", "worker_token": "tok",
    }
    assert captured["headers"]["Authorization"] == "Bearer tok"


def test_worker_local_result_snapshot_replay(client, tmp_path, monkeypatch):
    import httpx

    worker_runtime.save_runtime_config(
        mode="worker", cloud_url="https://a.app", sharecode="abc", data_dir=tmp_path,
    )
    creds = tmp_path / "worker" / "credentials.json"
    creds.parent.mkdir(parents=True, exist_ok=True)
    creds.write_text(json.dumps({"token": "tok"}), encoding="utf-8")
    job = {
        "id": "job123", "kind": "strategy", "created_at": "2026-12-27T12:00:00Z",
        "started_at": "2026-12-27T12:00:01Z",
        "config": {"strategy_id": "first_limit_up", "start": "2026-01-01", "end": "2026-12-07"},
    }
    result = {"stats": {"sharpe": 1.1, "total_return": 0.2}}
    saved = worker_runtime.save_local_worker_result(tmp_path, "job123", result, job=job)
    assert saved.is_file() and worker_runtime.has_local_worker_result(tmp_path, "job123")

    def fail_cloud(*args, **kwargs):
        raise AssertionError("本机已有结果快照时不应访问云端")

    monkeypatch.setattr(httpx, "get", fail_cloud)
    detail = client.get("/api/backtest-jobs/job123")
    assert detail.status_code == 200
    assert detail.json()["job_id"] == "job123"
    assert detail.json()["status"] == "succeeded"
    assert detail.json()["has_result"] is True
    assert detail.json()["strategy_id"] == "first_limit_up"
    replay = client.get("/api/backtest-jobs/job123/result")
    assert replay.status_code == 200
    assert replay.json()["stats"]["sharpe"] == 1.1

    class FakeResp:
        status_code = 200
        content = json.dumps({
            "jobs": [{"job_id": "job123", "status": "succeeded", "has_result": False}],
            "total": 1,
        }).encode()
        headers = {"content-type": "application/json"}

    monkeypatch.setattr(httpx, "get", lambda *args, **kwargs: FakeResp())
    listed = client.get("/api/backtest-jobs/list?kind=strategy")
    assert listed.status_code == 200
    assert listed.json()["jobs"][0]["has_result"] is True


def test_worker_local_proxy_rejects_html_upstream(client, tmp_path, monkeypatch):
    import httpx
    from fastapi import HTTPException

    worker_runtime.save_runtime_config(
        mode="worker", cloud_url="https://a.app", sharecode="abc", data_dir=tmp_path,
    )
    creds = tmp_path / "worker" / "credentials.json"
    creds.parent.mkdir(parents=True, exist_ok=True)
    creds.write_text(json.dumps({"token": "tok"}), encoding="utf-8")
    monkeypatch.setattr(
        httpx, "get",
        lambda *args, **kwargs: httpx.Response(
            200, text="<html>old cloud</html>", headers={"content-type": "text/html"},
        ),
    )
    with pytest.raises(HTTPException) as exc:
        workers_api.proxy_worker_cloud_get("/api/workers/tasks/abc")
    assert exc.value.status_code == 502
    assert "云端尚未升级" in exc.value.detail


def test_worker_http_flow(client, tmp_path):
    r = client.post("/api/workers/register", json={
        "name": "desktop", "app_version": "1", "protocol_version": "1", "platform": "linux",
    })
    assert r.status_code == 200
    reg = r.json()
    headers = {"Authorization": f"Bearer {reg['token']}"}
    assert reg["status"] == "pending"
    assert client.get("/api/workers/me", headers={"X-Worker-Token": reg["token"]}).status_code == 200
    assert client.get(f"/api/workers/me?worker_token={reg['token']}").status_code == 200
    assert client.post("/api/workers/tasks/claim", headers=headers, json={}).status_code == 403
    client.post(f"/api/backtest-workers/nodes/{reg['node_id']}/approve")
    f = tmp_path / "kline_daily" / "date=2024-01-02" / "part.parquet"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"parquet")
    hb = client.post("/api/workers/heartbeat", headers=headers, json={
        "app_version": "1", "protocol_version": "1", "platform": "linux", "data_revision": "rev",
        "activity": "syncing_data", "activity_progress": {"phase": "syncing_data", "current": 3, "total": 10, "percent": 30.0},
    })
    assert hb.status_code == 200 and hb.json()["status"] == "enabled" and hb.json()["protocol_ok"] is True
    me = client.get("/api/workers/me", headers=headers).json()
    assert me["activity"] == "syncing_data"
    assert me["activity_progress"]["current"] == 3
    # manifest + file download
    m = client.get("/api/workers/data/manifest", headers=headers).json()
    rel = m["tables"]["kline_daily"]["files"][0]["path"]
    assert client.get(f"/api/workers/data/files/{rel}", headers=headers).content == b"parquet"
    # enqueue remote task and claim
    store = workers_api.get_store()
    cfg = {"strategy_id": "s", "symbols": None, "start": "2024-01-01", "end": "2024-01-05"}
    job = store.create(
        request_key="remote-http", kind="strategy", config=cfg,
        data_revisions={}, dispatch="remote",
    )
    claim = client.post("/api/workers/tasks/claim", headers=headers, json={"data_revision": m["revision"]})
    assert claim.status_code == 200 and claim.json()["id"] == job["id"]
    payload = gzip.compress(json.dumps({"stats": {"sharpe": 1.1, "total_return": 0.2}, "config": cfg}).encode())
    up = client.post(
        f"/api/workers/tasks/{job['id']}/result?success=true",
        headers={**headers, "Content-Type": "application/gzip"}, content=payload,
    )
    assert up.status_code == 200, up.text
    assert store.get(job["id"])["state"] == "succeeded"
    assert claim.json()["task"]["kind"] == "backtest"
    mine = client.get("/api/workers/tasks/mine", headers=headers).json()
    assert mine["total"] == 1 and mine["jobs"][0]["status"] == "succeeded"
    assert mine["stats"]["succeeded"] == 1
    filtered = client.get("/api/workers/tasks/mine?status=failed", headers=headers).json()
    assert filtered["total"] == 0
    detail = client.get(f"/api/workers/tasks/{job['id']}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["job_id"] == job["id"]
    result = client.get(f"/api/workers/tasks/{job['id']}/result", headers=headers)
    assert result.status_code == 200
    assert result.json()["stats"]["sharpe"] == 1.1

    # worker 只能读取自己领取过的任务
    other = client.post("/api/workers/register", json={"name": "other"}).json()
    client.post(f"/api/backtest-workers/nodes/{other['node_id']}/approve")
    other_headers = {"Authorization": f"Bearer {other['token']}"}
    assert client.get(f"/api/workers/tasks/{job['id']}", headers=other_headers).status_code == 404
    assert client.get(f"/api/workers/tasks/{job['id']}/result", headers=other_headers).status_code == 404


def test_worker_incremental_sync(client, tmp_path, monkeypatch):
    import contextlib

    import httpx

    from app.services.worker_data_sync import sync_worker_data

    rel = "kline_daily/date=2024-01-03/part.parquet"
    f = tmp_path / rel
    f.parent.mkdir(parents=True)
    f.write_bytes(b"cloud-data")

    reg = client.post("/api/workers/register", json={
        "name": "desktop", "app_version": "1", "protocol_version": "1", "platform": "linux",
    }).json()
    token = reg["token"]
    headers = {"Authorization": f"Bearer {token}"}
    client.post(f"/api/backtest-workers/nodes/{reg['node_id']}/approve")
    client.post("/api/workers/heartbeat", headers=headers, json={
        "app_version": "1", "protocol_version": "1", "platform": "linux", "data_revision": "",
    })

    class FakeResp:
        def __init__(self, resp):
            self._resp = resp
        def raise_for_status(self):
            return self._resp.raise_for_status()
        def iter_bytes(self, chunk_size=1024):
            yield self._resp.content
        def json(self):
            return self._resp.json()

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass
        def get(self, url, headers=None, **kwargs):
            path = url.replace("http://testserver", "")
            return FakeResp(client.get(path, headers=headers))
        @contextlib.contextmanager
        def stream(self, method, url, headers=None, **kwargs):
            path = url.replace("http://testserver", "")
            yield FakeResp(client.get(path, headers=headers))
        def close(self):
            pass

    monkeypatch.setattr(httpx, "Client", FakeClient)
    worker_data = tmp_path / "worker-data"
    progress_events = []
    first = sync_worker_data(
        cloud_url="http://testserver", token=token, data_dir=worker_data,
        progress_cb=progress_events.append,
    )
    assert first["downloaded"] == 1
    assert progress_events and progress_events[-1]["current"] == progress_events[-1]["total"]
    assert progress_events[-1]["percent"] == 100.0
    target = worker_data / rel
    assert target.read_bytes() == b"cloud-data"
    second = sync_worker_data(cloud_url="http://testserver", token=token, data_dir=worker_data)
    assert second["downloaded"] == 0 and second["skipped"] >= 1
    assert (worker_data / "worker" / "sync_state.json").exists()


def test_worker_sync_downloads_research_baselines(client, tmp_path, monkeypatch):
    """云端构建的研究基准必须能同步到 worker，否则远程初检无法通过锁定依赖校验。"""
    import contextlib

    import httpx

    from app.services.worker_data_sync import sync_worker_data

    rel = "backtest_jobs/research_baselines/local-4c5d.parquet"
    f = tmp_path / rel
    f.parent.mkdir(parents=True)
    f.write_bytes(b"baseline-parquet")

    reg = client.post("/api/workers/register", json={
        "name": "desktop", "app_version": "1", "protocol_version": "1", "platform": "linux",
    }).json()
    token = reg["token"]
    headers = {"Authorization": f"Bearer {token}"}
    client.post(f"/api/backtest-workers/nodes/{reg['node_id']}/approve")

    class FakeResp:
        def __init__(self, resp):
            self._resp = resp
        def raise_for_status(self):
            return self._resp.raise_for_status()
        def iter_bytes(self, chunk_size=1024):
            yield self._resp.content
        def json(self):
            return self._resp.json()

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass
        def get(self, url, headers=None, **kwargs):
            path = url.replace("http://testserver", "")
            return FakeResp(client.get(path, headers=headers))
        @contextlib.contextmanager
        def stream(self, method, url, headers=None, **kwargs):
            path = url.replace("http://testserver", "")
            yield FakeResp(client.get(path, headers=headers))
        def close(self):
            pass

    monkeypatch.setattr(httpx, "Client", FakeClient)
    worker_data = tmp_path / "worker-data"
    result = sync_worker_data(
        cloud_url="http://testserver", token=token, data_dir=worker_data,
    )
    assert result["downloaded"] >= 1
    assert (worker_data / rel).read_bytes() == b"baseline-parquet"


def test_worker_claim_requires_fresh_data_revision_when_task_waiting(client, tmp_path):
    from app.api import workers as workers_api

    reg = client.post("/api/workers/register", json={
        "name": "desktop", "app_version": "1", "protocol_version": "1", "platform": "linux",
    }).json()
    headers = {"Authorization": f"Bearer {reg['token']}"}
    client.post(f"/api/backtest-workers/nodes/{reg['node_id']}/approve")
    f = tmp_path / "kline_daily" / "date=2024-01-02" / "part.parquet"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"parquet")
    manifest = client.get("/api/workers/data/manifest", headers=headers).json()
    store = workers_api.get_store()
    job = store.create(
        request_key="remote-stale-claim", kind="strategy",
        config={"strategy_id": "s", "symbols": None, "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={}, dispatch="remote",
    )
    stale = client.post(
        "/api/workers/tasks/claim", headers=headers, json={"data_revision": "old-revision"},
    )
    assert stale.status_code == 200
    body = stale.json()
    assert body["needs_sync"] is True
    assert body["current_manifest_revision"] == manifest["revision"]
    assert store.get(job["id"])["state"] == "queued"

    fresh = client.post(
        "/api/workers/tasks/claim", headers=headers, json={"data_revision": manifest["revision"]},
    )
    assert fresh.status_code == 200
    assert fresh.json()["id"] == job["id"]


def test_worker_definitions_auto_sync(client, tmp_path, monkeypatch):
    import contextlib

    import httpx

    from app.services.worker_definition_sync import sync_worker_definitions

    cloud = tmp_path / "cloud"
    monkeypatch.setattr(settings, "data_dir", cloud)
    strat = cloud / "strategies" / "custom" / "custom_demo.py"
    strat.parent.mkdir(parents=True)
    strat.write_text(
        'META = {"id": "custom_demo", "name": "demo", "description": "", "tags": []}\n\n'
        "def compute(df):\n    return df\n",
        encoding="utf-8",
    )
    sig = cloud / "user_data" / "custom_signals" / "sig_demo.json"
    sig.parent.mkdir(parents=True)
    sig.write_text(json.dumps({"id": "sig_demo", "name": "demo", "expression": "close > open"}), encoding="utf-8")

    reg = client.post("/api/workers/register", json={
        "name": "desktop", "app_version": "1", "protocol_version": "1", "platform": "linux",
    }).json()
    token = reg["token"]
    headers = {"Authorization": f"Bearer {token}"}
    client.post(f"/api/backtest-workers/nodes/{reg['node_id']}/approve")
    client.post("/api/workers/heartbeat", headers=headers, json={
        "app_version": "1", "protocol_version": "1", "platform": "linux", "data_revision": "",
    })
    manifest = client.get("/api/workers/definitions/manifest", headers=headers).json()
    assert {item["path"] for item in manifest["files"]} == {
        "strategies/custom/custom_demo.py",
        "user_data/custom_signals/sig_demo.json",
    }
    archive = client.get("/api/workers/definitions/archive", headers=headers)
    assert archive.status_code == 200 and archive.content[:2] == b"PK"

    class FakeResp:
        def __init__(self, resp):
            self._resp = resp
            self.content = resp.content

        def raise_for_status(self):
            return self._resp.raise_for_status()

        def json(self):
            return self._resp.json()

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, url, headers=None, **kwargs):
            return FakeResp(client.get(url.replace("http://testserver", ""), headers=headers))

        @contextlib.contextmanager
        def stream(self, method, url, headers=None, **kwargs):
            yield FakeResp(client.get(url.replace("http://testserver", ""), headers=headers))

        def close(self):
            pass

    monkeypatch.setattr(httpx, "Client", FakeClient)
    worker_data = tmp_path / "worker-data"
    first_progress: list[dict] = []
    first = sync_worker_definitions(
        cloud_url="http://testserver", token=token, data_dir=worker_data,
        progress_cb=first_progress.append,
    )
    assert first["downloaded"] == 2 and first["removed"] == 0
    assert first_progress[0]["phase"] == "syncing_definitions"
    assert first_progress[0]["current"] == 0 and first_progress[0]["total"] == 2
    assert first_progress[0]["percent"] == 0.0
    assert first_progress[-1]["current"] == 2 and first_progress[-1]["total"] == 2
    assert first_progress[-1]["percent"] == 100.0
    assert [item["current"] for item in first_progress] == sorted(
        item["current"] for item in first_progress
    )
    assert any(0 < item["percent"] < 100.0 for item in first_progress)
    worker_strat = worker_data / "strategies" / "custom" / "custom_demo.py"
    assert worker_strat.read_text(encoding="utf-8") == strat.read_text(encoding="utf-8")
    assert (worker_data / "user_data" / "custom_signals" / "sig_demo.json").is_file()
    assert (worker_data / "worker" / "definitions_state.json").is_file()

    second_progress: list[dict] = []
    second = sync_worker_definitions(
        cloud_url="http://testserver", token=token, data_dir=worker_data,
        progress_cb=second_progress.append,
    )
    assert second["downloaded"] == 0 and second["removed"] == 0
    assert second_progress == []

    # 本机定义被改小/删除时，TTL 到期后仍能识别并重新同步（不能取消本地变更检测）
    from app.services import worker_definition_sync

    monkeypatch.setattr(worker_definition_sync, "LOCAL_MATCH_TTL_SECONDS", 0.0)
    original_strategy = worker_strat.read_text(encoding="utf-8")
    worker_strat.write_text("x", encoding="utf-8")
    repaired = sync_worker_definitions(
        cloud_url="http://testserver", token=token, data_dir=worker_data,
    )
    assert repaired["downloaded"] == 2
    assert worker_strat.read_text(encoding="utf-8") == original_strategy
    worker_strat.unlink()
    restored = sync_worker_definitions(
        cloud_url="http://testserver", token=token, data_dir=worker_data,
    )
    assert restored["downloaded"] == 2
    assert worker_strat.read_text(encoding="utf-8") == original_strategy

    # 云端修改策略并删除信号；worker 本地多出的定义也会被移除
    strat.write_text(
        'META = {"id": "custom_demo", "name": "demo2", "description": "", "tags": []}\n\n'
        "def compute(df):\n    return df\n",
        encoding="utf-8",
    )
    sig.unlink()
    stale = worker_data / "strategies" / "custom" / "custom_stale.py"
    stale.write_text("stale", encoding="utf-8")
    third = sync_worker_definitions(cloud_url="http://testserver", token=token, data_dir=worker_data)
    assert third["downloaded"] == 1 and third["removed"] == 2
    assert "demo2" in worker_strat.read_text(encoding="utf-8")
    assert not (worker_data / "user_data" / "custom_signals" / "sig_demo.json").exists()
    assert not stale.exists()


def test_worker_sync_fast_path_skips_when_revision_and_files_match(tmp_path, monkeypatch):
    from app.services import worker_data_sync

    f = tmp_path / "kline_daily" / "date=2024-01-02" / "part.parquet"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"restored-data")
    manifest = worker_data_sync.build_manifest(tmp_path)
    files = {
        entry["path"]: {"size": entry["size"], "sha256": entry["sha256"]}
        for table in manifest["tables"].values()
        for entry in table["files"]
    }
    worker_data_sync.write_sync_state(tmp_path, revision=manifest["revision"], files=files)

    def unexpected_hash(*args, **kwargs):
        raise AssertionError("revision 与文件清单一致时不应重新计算哈希")

    monkeypatch.setattr(worker_data_sync, "_sha256_file", unexpected_hash)
    result = worker_data_sync.sync_worker_data(
        cloud_url="http://unused", token="token", data_dir=tmp_path, manifest=manifest,
    )
    assert result["downloaded"] == 0
    assert result["skipped"] == 1 and result["files"] == 1


def test_worker_data_sync_fast_path_skips_local_scan_without_audit(tmp_path, monkeypatch):
    from app.services import worker_data_sync

    root = tmp_path / "data"
    for i in range(5):
        rel = f"kline_daily/date=2024-01-0{i+1}/part.parquet"
        target = root / rel
        target.parent.mkdir(parents=True)
        target.write_bytes(f"data-{i}".encode())
    manifest = worker_data_sync.build_manifest(root)
    files = {
        entry["path"]: {"size": entry["size"], "sha256": entry["sha256"]}
        for table in manifest["tables"].values()
        for entry in table["files"]
    }
    worker_data_sync.write_sync_state(root, revision=manifest["revision"], files=files)

    def unexpected_scan(*_args, **_kwargs):
        raise AssertionError("revision 与 state 一致且未到本地审计周期时不应扫描本地文件")

    monkeypatch.setattr(worker_data_sync, "_scan_local_parquet_sizes", unexpected_scan)
    result = worker_data_sync.sync_worker_data(
        cloud_url="http://unused", token="tok", data_dir=root,
        manifest=manifest, verify_local=False,
    )
    assert result["downloaded"] == 0
    assert result["skipped"] == 5 and result["files"] == 5 and result["changed"] == 0


def test_worker_data_sync_only_downloads_changed_entries_and_reports_them(tmp_path, monkeypatch):
    import contextlib
    import copy
    import hashlib
    from datetime import date, timedelta

    import httpx
    from urllib.parse import unquote

    from app.services import worker_data_sync

    root = tmp_path / "data"
    cloud_bytes = {}
    start = date(2024, 1, 1)
    for i in range(40):
        rel = f"kline_daily/date={(start + timedelta(days=i)).isoformat()}/part.parquet"
        payload = f"old-{i}".encode()
        target = root / rel
        target.parent.mkdir(parents=True)
        target.write_bytes(payload)
        cloud_bytes[rel] = payload
    manifest = worker_data_sync.build_manifest(root)
    state_files = {
        entry["path"]: {"size": entry["size"], "sha256": entry["sha256"]}
        for table in manifest["tables"].values()
        for entry in table["files"]
    }
    worker_data_sync.write_sync_state(root, revision=manifest["revision"], files=state_files)

    changed_rel = "kline_daily/date=2024-01-07/part.parquet"
    changed_bytes = b"new-cloud-partition"
    cloud_bytes[changed_rel] = changed_bytes
    cloud_manifest = copy.deepcopy(manifest)
    for table in cloud_manifest["tables"].values():
        for entry in table["files"]:
            if entry["path"] == changed_rel:
                entry["size"] = len(changed_bytes)
                entry["sha256"] = hashlib.sha256(changed_bytes).hexdigest()
    cloud_manifest["revision"] = worker_data_sync._compute_revision(cloud_manifest["tables"])

    streamed = []

    class FakeResp:
        def __init__(self, payload):
            self.content = payload

        def raise_for_status(self):
            pass

        def iter_bytes(self, chunk_size=1024):
            yield self.content

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        @contextlib.contextmanager
        def stream(self, method, url, headers=None, **kwargs):
            rel = unquote(url.split("/api/workers/data/files/", 1)[1])
            streamed.append(rel)
            yield FakeResp(cloud_bytes[rel])

        def close(self):
            pass

    monkeypatch.setattr(httpx, "Client", FakeClient)
    safe_calls = []
    original_safe_path = worker_data_sync._safe_local_path

    def counting_safe_path(root_arg, rel):
        safe_calls.append(rel)
        return original_safe_path(root_arg, rel)

    monkeypatch.setattr(worker_data_sync, "_safe_local_path", counting_safe_path)

    def unexpected_full_scan(*_args, **_kwargs):
        raise AssertionError("revision 变化但仅少量条目更新时不应全量扫描本地文件")

    monkeypatch.setattr(worker_data_sync, "_scan_local_parquet_sizes", unexpected_full_scan)
    progress = []
    result = worker_data_sync.sync_worker_data(
        cloud_url="http://unused", token="tok", data_dir=root,
        manifest=cloud_manifest, progress_cb=progress.append, verify_local=False,
    )
    assert result["downloaded"] == 1
    assert result["skipped"] == 39
    assert result["files"] == 40
    assert streamed == [changed_rel]
    # 只有真正需要下载的条目才走带 resolve 的 _safe_local_path。
    assert safe_calls == [changed_rel]
    assert (root / changed_rel).read_bytes() == changed_bytes
    # 进度只围绕本次实际待处理的 1 个文件，不再从 1/40 扫到 40/40。
    assert progress[0]["total"] == 1
    assert progress[-1]["total"] == 1 and progress[-1]["percent"] == 100.0


def test_worker_data_sync_detects_local_truncated_and_deleted_files(tmp_path, monkeypatch):
    import contextlib

    import httpx
    from urllib.parse import unquote

    from app.services import worker_data_sync

    root = tmp_path / "data"
    paths = [
        "kline_daily/date=2024-01-02/part.parquet",
        "kline_daily/date=2024-01-03/part.parquet",
        "kline_daily/date=2024-01-04/part.parquet",
    ]
    cloud_bytes = {}
    for idx, rel in enumerate(paths):
        payload = f"cloud-{idx}-payload".encode()
        cloud_bytes[rel] = payload
        target = root / rel
        target.parent.mkdir(parents=True)
        target.write_bytes(payload)
    manifest = worker_data_sync.build_manifest(root)
    state_files = {
        entry["path"]: {"size": entry["size"], "sha256": entry["sha256"]}
        for table in manifest["tables"].values()
        for entry in table["files"]
    }
    worker_data_sync.write_sync_state(root, revision=manifest["revision"], files=state_files)

    # revision 未变，但本地一个文件被截断、一个文件被删除。
    (root / paths[0]).write_bytes(b"x")
    (root / paths[1]).unlink()

    streamed = []

    class FakeResp:
        def __init__(self, payload):
            self.content = payload

        def raise_for_status(self):
            pass

        def iter_bytes(self, chunk_size=1024):
            yield self.content

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        @contextlib.contextmanager
        def stream(self, method, url, headers=None, **kwargs):
            rel = unquote(url.split("/api/workers/data/files/", 1)[1])
            streamed.append(rel)
            yield FakeResp(cloud_bytes[rel])

        def close(self):
            pass

    monkeypatch.setattr(httpx, "Client", FakeClient)
    result = worker_data_sync.sync_worker_data(
        cloud_url="http://unused", token="tok", data_dir=root, manifest=manifest,
    )
    assert result["downloaded"] == 2
    assert result["skipped"] == 1
    assert set(streamed) == {paths[0], paths[1]}
    for rel in paths:
        assert (root / rel).read_bytes() == cloud_bytes[rel]


def test_register_reuses_machine_identity_and_keeps_approval(client):
    body = {
        "name": "desktop", "app_version": "1", "protocol_version": "1",
        "platform": "Windows 10", "machine_id": "win:machine-a",
    }
    first = client.post("/api/workers/register", json=body).json()
    assert first["status"] == "pending" and first["reused"] is False

    second = client.post("/api/workers/register", json=body).json()
    assert second["node_id"] == first["node_id"]
    assert second["token"] != first["token"]
    assert second["status"] == "pending" and second["reused"] is True

    nodes = client.get("/api/backtest-workers/nodes").json()["nodes"]
    assert len(nodes) == 1
    assert nodes[0]["id"] == first["node_id"]
    assert nodes[0]["machine_fingerprint"] and len(nodes[0]["machine_fingerprint"]) == 12
    assert "machine_key" not in nodes[0]

    other = client.post("/api/workers/register", json={**body, "machine_id": "win:machine-b"}).json()
    assert other["node_id"] != first["node_id"]
    assert len(client.get("/api/backtest-workers/nodes").json()["nodes"]) == 2

    client.post(f"/api/backtest-workers/nodes/{first['node_id']}/approve")
    again = client.post("/api/workers/register", json=body).json()
    assert again["node_id"] == first["node_id"] and again["status"] == "enabled"
    assert client.get(
        "/api/workers/me", headers={"Authorization": f"Bearer {first['token']}"},
    ).status_code == 401
    assert client.get(
        "/api/workers/me", headers={"Authorization": f"Bearer {again['token']}"},
    ).status_code == 200


def test_heartbeat_binds_legacy_node_to_machine_identity(client):
    store = workers_api.get_store()
    node = store.create_worker_node(
        name="legacy", token_hash=workers_api._token_hash("tok-legacy"),
        app_version="0.5.3", protocol_version="1", platform="Windows 10",
    )
    store.approve_worker_node(node["id"])
    headers = {"Authorization": "Bearer tok-legacy"}
    hb = client.post("/api/workers/heartbeat", headers=headers, json={
        "app_version": "0.5.3", "protocol_version": "1", "platform": "Windows 10",
        "machine_id": "win:legacy-machine",
    })
    assert hb.status_code == 200 and hb.json()["status"] == "enabled"
    assert store.get_worker_node(node["id"])["machine_key"] is not None

    reg = client.post("/api/workers/register", json={
        "name": "legacy", "app_version": "0.5.3", "protocol_version": "1",
        "platform": "Windows 10", "machine_id": "win:legacy-machine",
    }).json()
    assert reg["node_id"] == node["id"] and reg["status"] == "enabled"
    assert len(store.list_worker_nodes()) == 1


def test_legacy_sharecode_node_json_is_normalized_without_reregister(tmp_path):
    data_dir = tmp_path / "legacy-data"
    worker_runtime._save_node_identity(
        data_dir, node_id="node-legacy", name="pc",
        cloud_url="https://a.app/?sharecode=xyz", token="tok", sharecode="",
    )

    class NoRegisterClient:
        token = None
        def post(self, *args, **kwargs):
            raise AssertionError("should reuse existing identity")

    worker_runtime._register_if_needed(NoRegisterClient(), data_dir, "https://a.app", "xyz")
    node = json.loads((data_dir / "worker" / "node.json").read_text(encoding="utf-8"))
    assert node["node_id"] == "node-legacy"
    assert node["cloud_url"] == "https://a.app"
    assert node["sharecode"] == "xyz"
    creds = json.loads((data_dir / "worker" / "credentials.json").read_text(encoding="utf-8"))
    assert creds["token"] == "tok"


def test_machine_id_falls_back_to_persistent_file(tmp_path, monkeypatch):
    monkeypatch.setattr(worker_runtime, "_os_machine_id", lambda: "")
    first = worker_runtime.get_machine_id(tmp_path)
    second = worker_runtime.get_machine_id(tmp_path)
    assert first.startswith("file:") and second == first
    assert (tmp_path / "worker" / "machine_id").is_file()


def test_manifest_revision_change_does_not_fail_queued_tasks(tmp_path):
    store = _store(tmp_path)
    node = store.create_worker_node(
        name="pc", token_hash="h2", app_version="1", protocol_version="1", platform="linux",
    )
    store.approve_worker_node(node["id"])
    job = store.create(
        request_key="remote-stale", kind="strategy",
        config={"strategy_id": "s", "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={}, dispatch="remote",
    )
    assert store.get(job["id"])["state"] == "queued"
    claimed = store.claim_worker_task(node_id=node["id"])
    assert claimed["id"] == job["id"] and claimed["state"] == "running"


def test_initial_assessment_dispatches_to_remote_worker_when_local_disabled(tmp_path, monkeypatch):
    from datetime import date

    from app.services import remote_dispatch
    from app.services.performance_catalog import PerformanceCatalog
    from app.services.performance_strategy_jobs import PerformanceStrategyJobs

    monkeypatch.setattr(remote_dispatch, "local_strategy_enabled", lambda: False)
    monkeypatch.setattr("app.backtest.worker.encode_backtest_config", lambda config: {
        "strategy_id": config.strategy_id, "start": config.start.isoformat(),
        "end": config.end.isoformat(), "mode": config.mode, "matching": config.matching,
        "symbols": config.symbols,
    })
    store = _store(tmp_path)
    PerformanceCatalog(store).reconcile(
        [("strategy", "demo", "Demo", True, {"source": "v1", "meta": {}, "overrides": {}, "signals": {}})],
        kind="strategy",
    )
    jobs = PerformanceStrategyJobs(store)
    outcome = jobs.assess(
        "demo", earliest=date(2020, 1, 1), latest=date(2025, 1, 1), data_revisions={"daily": "rev"},
    )
    with store.connection() as conn:
        row = conn.execute(
            "SELECT dispatch, worker_id FROM jobs WHERE id=?",
            (outcome["job_id"],),
        ).fetchone()
    assert row is not None and row[0] == "remote" and row[1] is None
    # 任一已通过节点（即使 manifest 版本已变）可领取该初检任务
    node = store.create_worker_node(
        name="pc", token_hash="h3", app_version="1", protocol_version="1", platform="linux",
    )
    store.approve_worker_node(node["id"])
    claimed = store.claim_worker_task(node_id=node["id"])
    assert claimed["id"] == outcome["job_id"]

    # 远程任务包下发策略定义指纹，worker 不依赖云端数据库的版本序号
    from app.services.remote_jobs import build_claim_task
    task = build_claim_task(store, claimed)
    row = PerformanceCatalog(store).list_current()[0]
    assert task["performance_strategy_version"] == int(row["version"])
    assert task["performance_strategy_fingerprint"] == row["fingerprint"]

    # retry 同样走远程派发
    with store.connection() as conn:
        conn.execute("UPDATE jobs SET state='failed', error='boom' WHERE id=?", (outcome["job_id"],))
        conn.commit()
    retried = jobs.retry(outcome["job_id"], data_revisions={"daily": "rev"})
    with store.connection() as conn:
        row = conn.execute("SELECT dispatch FROM jobs WHERE id=?", (retried["job_id"],)).fetchone()
    assert row is not None and row[0] == "remote"


def test_all_job_kinds_can_be_dispatched_to_remote_worker(tmp_path):
    store = _store(tmp_path)
    node = store.create_worker_node(name="pc", token_hash="hk", app_version="1", protocol_version="1", platform="linux")
    store.approve_worker_node(node["id"])
    created = [
        store.create(request_key=f"kind-{kind}", kind=kind, config={"strategy_id": "s"}, data_revisions={}, dispatch="remote")
        for kind in ("strategy", "robust_optimize", "walkforward", "mcp_research")
    ]
    for item in created:
        claimed = store.claim_worker_task(node_id=node["id"])
        assert claimed is not None and claimed["id"] == item["id"]
        store.complete_worker_task(item["id"], node["id"], result_path=None, metrics={}, state="failed", error="x")



def _insert_signal_job(store, request_key, kind, config):
    from app.services.backtest_job_store import now
    from uuid import uuid4

    job_id = uuid4().hex[:20]
    with store.connection() as conn:
        conn.execute(
            "INSERT INTO jobs (id, request_key, kind, state, config, progress, data_revisions, "
            "created_at, dispatch) VALUES (?,?,?,'queued',?,'[]','{}',?, 'remote')",
            (job_id, request_key, kind, json.dumps(config), now()),
        )
        conn.commit()
    return store.get(job_id)

def test_claim_builds_tasks_for_all_job_kinds(tmp_path, monkeypatch):
    from app.api import backtest_jobs
    from app.services import remote_dispatch
    from app.services.remote_jobs import build_claim_task

    monkeypatch.setattr(remote_dispatch, "local_strategy_enabled", lambda: False)
    store = _store(tmp_path)
    node = store.create_worker_node(name="pc", token_hash="h-all", app_version="1", protocol_version="1", platform="linux")
    store.approve_worker_node(node["id"])
    cases = [
        ("strategy", {"strategy_id": "s", "symbols": None, "start": "2024-01-01", "end": "2024-01-05"}),
        ("robust_optimize", {"strategy_id": "s", "symbols": None, "start": "2024-01-01", "end": "2024-01-05"}),
        ("walkforward", {"strategy_id": "s", "symbols": None, "start": "2024-01-01", "end": "2024-01-05"}),
        ("mcp_research", {"backtest": {"strategy_id": "s", "symbols": None, "start": "2024-01-01", "end": "2024-01-05"}}),
        ("signal_assessment", {"signal": {"id": "s"}, "baseline": {}}),
        ("signal_scan", {"signal": {"id": "s"}, "baseline": {}}),
        ("agent_research", {"subject": "s", "plan_fingerprint": "f", "request": {}}),
    ]
    for index, (kind, cfg) in enumerate(cases):
        if kind in ("signal_assessment", "signal_scan", "agent_research"):
            _insert_signal_job(store, f"kind-{index}", kind, cfg)
        else:
            store.create(request_key=f"kind-{index}", kind=kind, config=cfg, data_revisions={})
    # 远程任务会被按顺序领取；每种任务都能构建有效执行包
    for kind, cfg in cases:
        claimed = store.claim_worker_task(node_id=node["id"])
        assert claimed is not None and claimed["kind"] == kind
        if kind in ("robust_optimize", "walkforward"):
            monkeypatch.setattr(backtest_jobs, "_rebuild_config", lambda k, c: c)
            from app.backtest import worker as backtest_worker
            monkeypatch.setattr(backtest_worker, "make_worker_task", lambda k, d, c: {"kind": k, "data_dir": str(d), "config": dict(c)})
        if kind == "agent_research":
            task = build_claim_task(store, claimed)
            assert task["kind"] == "agent_research" and task["research_config"] == claimed["config"]
        else:
            task = build_claim_task(store, claimed)
            assert task["kind"] in ("backtest", "robust_optimize", "walkforward", "signal_assessment", "signal_scan")
        store.complete_worker_task(claimed["id"], node["id"], result_path=None, metrics={}, state="failed", error="done")


def test_signal_task_detail_upload_and_completion(client, tmp_path):
    from app.api import workers as workers_api

    r = client.post("/api/workers/register", json={
        "name": "desktop", "app_version": "1", "protocol_version": "1", "platform": "linux",
    })
    assert r.status_code == 200
    reg = r.json()
    headers = {"Authorization": f"Bearer {reg['token']}"}
    client.post(f"/api/backtest-workers/nodes/{reg['node_id']}/approve")
    store = workers_api.get_store()
    job = _insert_signal_job(store, "remote-sig", "signal_assessment",
                             {"signal": {"id": "s"}, "baseline": {}})
    claim = client.post("/api/workers/tasks/claim", headers=headers, json={})
    assert claim.status_code == 200 and claim.json()["task"]["kind"] == "signal_assessment"
    up = client.post(f"/api/workers/tasks/{job['id']}/signal-detail", headers=headers, content=b"parquet-bytes")
    assert up.status_code == 200, up.text
    assert store.signal_detail_path(job["id"]).read_bytes() == b"parquet-bytes"
    payload = gzip.compress(json.dumps({"status": "insufficient_data", "reason": "x"}).encode())
    res = client.post(
        f"/api/workers/tasks/{job['id']}/result?success=true",
        headers={**headers, "Content-Type": "application/gzip"}, content=payload,
    )
    assert res.status_code == 200, res.text
    assert store.get(job["id"])["state"] == "succeeded"
    assert store.signal_detail_path(job["id"]).is_file()


def test_prepare_remote_task_rebinds_worker_paths(tmp_path):
    job = {"id": "j1", "task": {"kind": "signal_assessment", "data_dir": "/server/data", "config": {}}}
    task = worker_runtime._prepare_remote_task(job, tmp_path)
    assert task["data_dir"] == str(tmp_path.resolve())
    assert task["signal_detail_path"].startswith(str(tmp_path.resolve() / "backtest_jobs" / "results"))
    agent = {"id": "j2", "task": {"kind": "agent_research", "data_dir": "/server/data", "timeout_seconds": 60, "research_config": {}}}
    prepared = worker_runtime._prepare_remote_task(agent, tmp_path)
    assert prepared["deadline"] > 0


def test_dispatch_target_covers_all_job_kinds(tmp_path, monkeypatch):
    from app.services import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_strategy_enabled", lambda: False)
    for kind in ("strategy", "robust_optimize", "walkforward", "mcp_research",
                 "signal_assessment", "signal_scan", "agent_research"):
        assert remote_dispatch.dispatch_for_job(kind) == "remote"



def test_definition_sync_fast_match_does_not_download_archive_or_emit_progress(
    tmp_path, monkeypatch,
):
    import httpx

    from app.services.worker_definition_sync import (
        build_definition_manifest,
        sync_worker_definitions,
    )

    root = tmp_path / "worker-data"
    strategy = root / "strategies" / "custom" / "demo.py"
    strategy.parent.mkdir(parents=True)
    strategy.write_text("# demo\n", encoding="utf-8")
    manifest = build_definition_manifest(root)
    # 写入与云端清单一致的本地状态, 模拟首次同步已完成。
    state = root / "worker" / "definitions_state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps({
        "revision": manifest["revision"],
        "files": {item["path"]: {"size": item["size"], "sha256": item["sha256"]}
                  for item in manifest["files"]},
    }), encoding="utf-8")

    manifest_gets = 0
    archive_gets = 0

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def get(self, url, headers=None, **kwargs):
            nonlocal manifest_gets, archive_gets
            if "/definitions/manifest" in url:
                manifest_gets += 1
                return FakeResp(manifest)
            if "/definitions/archive" in url:
                archive_gets += 1
                raise AssertionError("revision 未变时不应下载 archive")
            raise AssertionError(url)

        def close(self):
            pass

    monkeypatch.setattr(httpx, "Client", FakeClient)
    events: list[dict] = []
    for _ in range(3):
        result = sync_worker_definitions(
            cloud_url="https://cloud.example", token="tok", data_dir=root,
            progress_cb=events.append,
        )
        assert result["downloaded"] == 0 and result["removed"] == 0
    assert manifest_gets == 3
    assert archive_gets == 0
    assert events == []


def _write_ready_definition_state(root):
    from app.services.worker_definition_sync import build_definition_manifest

    manifest = build_definition_manifest(root)
    state = root / "worker" / "definitions_state.json"
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({
        "revision": manifest["revision"],
        "files": {item["path"]: {"size": item["size"], "sha256": item["sha256"]}
                  for item in manifest["files"]},
    }), encoding="utf-8")
    return manifest


def test_definition_fast_match_caches_full_local_scan(tmp_path, monkeypatch):
    from app.services import worker_definition_sync

    root = tmp_path / "worker-data"
    files = root / "strategies" / "custom"
    files.mkdir(parents=True)
    for i in range(25):
        (files / f"demo_{i}.py").write_text(f"# demo {i}\n", encoding="utf-8")
    manifest = _write_ready_definition_state(root)
    worker_definition_sync.invalidate_definition_match_cache(root)
    entries = worker_definition_sync._manifest_entries(manifest)
    calls: list[str] = []
    original = worker_definition_sync._local_size_matches

    def counting(root_arg, rel, size):
        calls.append(rel)
        return original(root_arg, rel, size)

    monkeypatch.setattr(worker_definition_sync, "_local_size_matches", counting)
    monkeypatch.setattr(
        worker_definition_sync, "_resolve_target",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("fast-match 不应逐条 resolve")),
    )
    for _ in range(4):
        assert worker_definition_sync._manifest_matches_local(
            root, manifest["revision"], entries,
        )
    assert len(calls) == 25


def test_definition_fast_match_detects_local_delete_immediately_and_truncate_after_ttl(
    tmp_path, monkeypatch,
):
    from app.services import worker_definition_sync

    root = tmp_path / "worker-data-delete"
    files = root / "strategies" / "custom"
    files.mkdir(parents=True)
    target = files / "demo.py"
    target.write_text("# demo content\n", encoding="utf-8")
    manifest = _write_ready_definition_state(root)
    entries = worker_definition_sync._manifest_entries(manifest)
    worker_definition_sync.invalidate_definition_match_cache(root)
    assert worker_definition_sync._manifest_matches_local(root, manifest["revision"], entries)
    target.unlink()
    # 目录 mtime 变化，删除无需等 TTL 即可识别。
    assert not worker_definition_sync._manifest_matches_local(root, manifest["revision"], entries)

    root2 = tmp_path / "worker-data-truncate"
    files2 = root2 / "strategies" / "custom"
    files2.mkdir(parents=True)
    target2 = files2 / "demo.py"
    target2.write_text("# demo content\n", encoding="utf-8")
    manifest2 = _write_ready_definition_state(root2)
    entries2 = worker_definition_sync._manifest_entries(manifest2)
    worker_definition_sync.invalidate_definition_match_cache(root2)
    assert worker_definition_sync._manifest_matches_local(root2, manifest2["revision"], entries2)
    target2.write_text("x", encoding="utf-8")
    monkeypatch.setattr(worker_definition_sync, "LOCAL_MATCH_TTL_SECONDS", 0.0)
    assert not worker_definition_sync._manifest_matches_local(root2, manifest2["revision"], entries2)


def test_worker_loop_unchanged_definitions_stay_idle_and_keep_claiming(tmp_path, monkeypatch):
    import threading

    from app.services.worker_definition_sync import build_definition_manifest

    root = tmp_path / "data"
    worker_runtime.save_runtime_config(
        mode="worker", cloud_url="https://cloud.example", data_dir=root,
    )
    (root / "worker" / "node.json").write_text(json.dumps({
        "node_id": "n1", "name": "desk", "cloud_url": "https://cloud.example", "sharecode": "",
    }), encoding="utf-8")
    (root / "worker" / "credentials.json").write_text(json.dumps({
        "node_id": "n1", "token": "tok",
    }), encoding="utf-8")
    (root / "worker" / "sync_state.json").write_text(
        json.dumps({"revision": "data-rev", "files": {}}), encoding="utf-8",
    )
    strategy = root / "strategies" / "custom" / "demo.py"
    strategy.parent.mkdir(parents=True)
    strategy.write_text("# demo\n", encoding="utf-8")
    manifest = build_definition_manifest(root)
    (root / "worker" / "definitions_state.json").write_text(json.dumps({
        "revision": manifest["revision"],
        "files": {item["path"]: {"size": item["size"], "sha256": item["sha256"]}
                  for item in manifest["files"]},
    }), encoding="utf-8")

    from app.services import worker_definition_sync

    local_scan_calls: list[str] = []
    original_local_size_matches = worker_definition_sync._local_size_matches

    def counting_local_size_matches(root_arg, rel, size):
        local_scan_calls.append(rel)
        return original_local_size_matches(root_arg, rel, size)

    monkeypatch.setattr(
        worker_definition_sync, "_local_size_matches", counting_local_size_matches,
    )

    stop = threading.Event()
    claims: list[dict] = []
    definition_manifest_gets = 0
    data_manifest_gets = 0
    archive_gets = 0
    data_sync_calls = 0
    status_updates: list[dict] = []

    class FakeResp:
        def __init__(self, payload):
            self._payload = payload

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.token = None

        def get(self, path, headers=None, **kwargs):
            nonlocal definition_manifest_gets, data_manifest_gets, archive_gets
            if path.startswith("https://cloud.example"):
                path = path[len("https://cloud.example"):].split("?", 1)[0]
            if path.startswith("/api/workers/data/manifest"):
                data_manifest_gets += 1
                return {"revision": "data-rev"}
            if path.startswith("/api/workers/definitions/manifest"):
                definition_manifest_gets += 1
                return FakeResp(manifest)
            if path.startswith("/api/workers/definitions/archive"):
                archive_gets += 1
                raise AssertionError("revision 未变时不应下载 archive")
            raise AssertionError(path)

        def post(self, path, payload=None):
            if path.startswith("/api/workers/tasks/claim"):
                claims.append(payload or {})
                if len(claims) >= 2:
                    stop.set()
                return {}
            raise AssertionError(path)

        def close(self):
            pass

    def fake_sync_data(*_args, **_kwargs):
        nonlocal data_sync_calls
        data_sync_calls += 1
        return {"downloaded": 0}

    def fake_heartbeat(*_args, **_kwargs):
        return {"status": "enabled", "protocol_ok": True}

    original_set_status = worker_runtime._set_status

    def record_status(data_dir, **updates):
        status_updates.append(dict(updates))
        return original_set_status(data_dir, **updates)

    monkeypatch.setattr(worker_runtime, "_STOP", stop)
    monkeypatch.setattr(worker_runtime, "POLL_SECONDS", 0.01)
    import httpx

    monkeypatch.setattr(worker_runtime, "WorkerCloudClient", FakeClient)
    monkeypatch.setattr(httpx, "Client", FakeClient)
    monkeypatch.setattr(worker_runtime, "_register_if_needed", lambda *a, **k: None)
    monkeypatch.setattr(worker_runtime, "_sync_with_heartbeat", fake_sync_data)
    monkeypatch.setattr(worker_runtime, "_post_heartbeat", fake_heartbeat)
    monkeypatch.setattr(worker_runtime, "_set_status", record_status)
    monkeypatch.setattr(worker_runtime, "settings", worker_runtime.settings)
    monkeypatch.setattr(worker_runtime.settings, "data_dir", root)

    worker_runtime._worker_loop(root)

    assert len(claims) == 2
    assert definition_manifest_gets == 2
    assert archive_gets == 0
    # 本地 sync_state 的 revision 已与云端一致：首次启动不再为 data 拉 manifest 或全量扫描。
    assert data_manifest_gets == 0
    assert data_sync_calls == 0
    assert claims[0]["data_revision"] == "data-rev"
    # 首轮全量校验 1 个文件，第二轮 revision 未变命中缓存，不再逐文件 stat。
    assert len(local_scan_calls) == 1
    syncing_defs = [
        update for update in status_updates
        if update.get("activity") == "syncing_definitions"
        or (update.get("activity_progress") or {}).get("phase") == "syncing_definitions"
    ]
    assert syncing_defs == []

def test_worker_loop_throttles_idle_sync_and_syncs_before_claim(tmp_path, monkeypatch):
    import threading
    import time as real_time
    from types import SimpleNamespace

    root = tmp_path / "data"
    worker_runtime.save_runtime_config(
        mode="worker", cloud_url="https://cloud.example", data_dir=root,
    )
    (root / "worker" / "node.json").write_text(json.dumps({
        "node_id": "n1", "name": "desk", "cloud_url": "https://cloud.example", "sharecode": "",
    }), encoding="utf-8")
    (root / "worker" / "credentials.json").write_text(json.dumps({
        "node_id": "n1", "token": "tok",
    }), encoding="utf-8")
    (root / "worker" / "sync_state.json").write_text(
        json.dumps({"revision": "rev1", "files": {}}), encoding="utf-8",
    )

    fake_now = [10.0]
    fake_time = SimpleNamespace(
        time=lambda: fake_now[0], strftime=real_time.strftime,
        gmtime=real_time.gmtime, monotonic=real_time.monotonic,
    )
    stop = threading.Event()
    cloud = {"revision": "rev1"}
    claim_payloads: list[dict] = []
    data_manifest_gets = 0
    sync_calls: list[bool] = []

    class FakeClient:
        def __init__(self, *args, **kwargs):
            self.token = None

        def get(self, path, headers=None, **kwargs):
            nonlocal data_manifest_gets
            if "/api/workers/data/manifest" in path:
                data_manifest_gets += 1
                return {"revision": cloud["revision"]}
            raise AssertionError(path)

        def post(self, path, payload=None):
            if "/api/workers/tasks/claim" not in path:
                raise AssertionError(path)
            claim_payloads.append(dict(payload or {}))
            count = len(claim_payloads)
            if count == 1:
                # 空闲时云端 revision 变化：尚未到 180 秒合并窗口，不应触发同步。
                cloud["revision"] = "rev2"
                return {}
            if count == 2:
                # 有任务待领取且本地仍为旧 revision，服务端要求先同步。
                assert claim_payloads[-1]["data_revision"] == "rev1"
                return {"needs_sync": True, "current_manifest_revision": "rev2"}
            assert claim_payloads[-1]["data_revision"] == "rev2"
            stop.set()
            return {}

        def close(self):
            pass

    def fake_sync_data(_client, data_dir, *, manifest, verify_local=True, **_kwargs):
        sync_calls.append(verify_local)
        (data_dir / "worker" / "sync_state.json").write_text(
            json.dumps({"revision": manifest["revision"], "files": {}}), encoding="utf-8",
        )
        return {"downloaded": 1}

    monkeypatch.setattr(worker_runtime, "time", fake_time)
    monkeypatch.setattr(worker_runtime, "_STOP", stop)
    monkeypatch.setattr(worker_runtime, "POLL_SECONDS", 0.01)
    monkeypatch.setattr(worker_runtime, "WorkerCloudClient", FakeClient)
    monkeypatch.setattr(worker_runtime, "_register_if_needed", lambda *a, **k: None)
    monkeypatch.setattr(worker_runtime, "_sync_with_heartbeat", fake_sync_data)
    monkeypatch.setattr(worker_runtime, "_sync_definitions_with_heartbeat", lambda *a, **k: {})
    monkeypatch.setattr(
        worker_runtime, "_post_heartbeat",
        lambda *a, **k: {
            "status": "enabled", "protocol_ok": True,
            "current_manifest_revision": cloud["revision"],
        },
    )
    monkeypatch.setattr(worker_runtime, "settings", worker_runtime.settings)
    monkeypatch.setattr(worker_runtime.settings, "data_dir", root)

    worker_runtime._worker_loop(root)

    assert [p["data_revision"] for p in claim_payloads] == ["rev1", "rev1", "rev2"]
    assert data_manifest_gets == 1
    assert sync_calls == [True]



def test_worker_reupload_failed_job_result_via_button_api(client, tmp_path):
    reg = client.post("/api/workers/register", json={
        "name": "desktop", "app_version": "1", "protocol_version": "1", "platform": "linux",
    }).json()
    headers = {"Authorization": f"Bearer {reg['token']}"}
    client.post(f"/api/backtest-workers/nodes/{reg['node_id']}/approve")
    store = workers_api.get_store()
    cfg = {"strategy_id": "s", "symbols": None, "start": "2024-01-01", "end": "2024-01-05"}
    job = store.create(
        request_key="remote-reupload-api", kind="strategy", config=cfg,
        data_revisions={}, dispatch="remote",
    )
    claim = client.post("/api/workers/tasks/claim", headers=headers, json={})
    assert claim.status_code == 200 and claim.json()["id"] == job["id"]
    hb_payload = {"app_version": "1", "protocol_version": "1", "platform": "linux"}
    # 模拟结果上传时网关 500：worker 上报失败，任务进入 failed
    fail = client.post(
        f"/api/workers/tasks/{job['id']}/result?success=false",
        headers={**headers, "Content-Type": "application/json"},
        json={"error": "Server error '500 Internal Server Error'"},
    )
    assert fail.status_code == 200, fail.text
    failed = store.get(job["id"])
    assert failed["state"] == "failed" and "500" in (failed["error"] or "")
    hb = client.post("/api/workers/heartbeat", headers=headers, json=hb_payload).json()
    assert "reupload_jobs" not in hb

    # 云端任务池点击「重新上传结果」
    resp = client.post(f"/api/backtest-jobs/{job['id']}/reupload-result")
    assert resp.status_code == 200, resp.text
    assert resp.json()["ok"] is True
    requested = store.get(job["id"])
    assert requested["reupload_requested_at"]
    hb = client.post("/api/workers/heartbeat", headers=headers, json=hb_payload).json()
    assert hb["reupload_jobs"] == [job["id"]]

    # worker 从本机快照重新上传成功：failed -> succeeded，清理重传标记并保留原耗时
    payload = gzip.compress(json.dumps({"stats": {"sharpe": 1.1, "total_return": 0.2}, "config": cfg}).encode())
    up = client.post(
        f"/api/workers/tasks/{job['id']}/result?success=true",
        headers={**headers, "Content-Type": "application/gzip"}, content=payload,
    )
    assert up.status_code == 200, up.text
    done = store.get(job["id"])
    assert done["state"] == "succeeded"
    assert done["error"] is None and done["result_path"]
    assert done["reupload_requested_at"] is None and done["reupload_error"] is None
    assert done["duration_ms"] == failed["duration_ms"]
    hb = client.post("/api/workers/heartbeat", headers=headers, json=hb_payload).json()
    assert "reupload_jobs" not in hb


def test_worker_reupload_status_clears_request_with_reason(client):
    reg = client.post("/api/workers/register", json={
        "name": "desktop2", "app_version": "1", "protocol_version": "1", "platform": "linux",
    }).json()
    headers = {"Authorization": f"Bearer {reg['token']}"}
    client.post(f"/api/backtest-workers/nodes/{reg['node_id']}/approve")
    store = workers_api.get_store()
    job = store.create(
        request_key="remote-reupload-missing", kind="strategy",
        config={"strategy_id": "s", "symbols": None, "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={}, dispatch="remote",
    )
    client.post("/api/workers/tasks/claim", headers=headers, json={})
    client.post(
        f"/api/workers/tasks/{job['id']}/result?success=false",
        headers={**headers, "Content-Type": "application/json"}, json={"error": "boom"},
    )
    assert client.post(f"/api/backtest-jobs/{job['id']}/reupload-result").status_code == 200
    status = client.post(
        f"/api/workers/tasks/{job['id']}/reupload-status",
        headers=headers, json={"ok": False, "error": "本机没有该任务的结果快照"},
    )
    assert status.status_code == 200, status.text
    row = store.get(job["id"])
    assert row["state"] == "failed" and row["error"] == "boom"
    assert row["reupload_requested_at"] is None
    assert row["reupload_error"] == "本机没有该任务的结果快照"
    # 非远程/非失败任务不能请求重传
    local = store.create(
        request_key="local-reupload-denied", kind="strategy",
        config={"strategy_id": "s", "symbols": None, "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={},
    )
    denied = client.post(f"/api/backtest-jobs/{local['id']}/reupload-result")
    assert denied.status_code == 409


def test_worker_reupload_local_result_posts_snapshot_and_reports_missing(tmp_path):
    data_dir = tmp_path
    worker_runtime.save_local_worker_result(
        data_dir, "job-ok", {"stats": {"sharpe": 1.2}},
        job={"kind": "strategy", "config": {"strategy_id": "s", "start": "2024-01-01", "end": "2024-01-05"}},
    )
    calls = []

    class FakeResp:
        def __init__(self, status=200, text=""):
            self.status_code = status
            self.text = text

    class FakeHttp:
        def __init__(self, status=200):
            self.status = status

        def post(self, url, content=None, headers=None, timeout=None, **kwargs):
            calls.append(("upload", url, content, headers))
            return FakeResp(self.status)

    class FakeClient:
        token = "tok"

        def __init__(self, status=200):
            self.http = FakeHttp(status)

        def url(self, path):
            return f"https://cloud.example{path}"

        def headers(self):
            return {"Authorization": "Bearer tok"}

        def post(self, path, payload=None):
            calls.append(("status", path, payload))
            return {}

    assert worker_runtime._reupload_local_result(FakeClient(), data_dir, "job-ok") is True
    assert calls[0][0] == "upload" and "/api/workers/tasks/job-ok/result?success=true" in calls[0][1]
    assert calls[0][2][:2] == b"\x1f\x8b"

    calls.clear()
    assert worker_runtime._reupload_local_result(FakeClient(), data_dir, "job-missing") is False
    assert calls == [("status", "/api/workers/tasks/job-missing/reupload-status", {
        "ok": False, "error": "本机没有该任务的结果快照",
    })]

    # 5xx 视为暂时失败：不上报失败原因，留待下一轮心跳重试
    calls.clear()
    assert worker_runtime._reupload_local_result(FakeClient(status=503), data_dir, "job-ok") is False
    assert len(calls) == 1 and calls[0][0] == "upload"
