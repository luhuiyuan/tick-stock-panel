from __future__ import annotations

import gzip
import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import workers as workers_api
from app.config import settings
from app.services import worker_runtime
from app.services.backtest_job_store import BacktestJobStore
from app.services.worker_data_sync import build_manifest


def _store(tmp_path) -> BacktestJobStore:
    return BacktestJobStore(tmp_path)


def test_remote_task_excluded_from_local_queue_and_recovery(tmp_path):
    store = _store(tmp_path)
    node = store.create_worker_node(name="pc", token_hash="h", app_version="1", protocol_version="1", platform="linux")
    store.approve_worker_node(node["id"])
    remote = store.create(
        request_key="remote-1", kind="strategy", config={"strategy_id": "s", "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={}, worker_data_revision="rev1",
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
        data_revisions={}, worker_data_revision="rev2",
    )
    assert store.claim_worker_task(node_id=node["id"], data_revision="rev2") is None  # pending
    store.approve_worker_node(node["id"])
    assert store.claim_worker_task(node_id=node["id"], data_revision="other") is None
    claimed = store.claim_worker_task(node_id=node["id"], data_revision="rev2")
    assert claimed["id"] == job["id"] and claimed["state"] == "running"
    assert store.claim_worker_task(node_id=node["id"], data_revision="rev2") is None  # single task
    hb = store.heartbeat_worker(
        node["id"], app_version="1", protocol_version="1", platform="linux",
        data_revision="rev2", running_job_id=job["id"], progress=[{"stage": "loaded"}],
    )
    assert hb == {"task_valid": True, "cancel": False}
    assert store.get_worker_task_for_upload(job["id"], node["id"], "rev2") is not None
    assert store.get_worker_task_for_upload(job["id"], node["id"], "rev3") is None
    done = store.complete_worker_task(job["id"], node["id"], result_path="r.json.gz", metrics={"sharpe": 1.2}, state="succeeded")
    assert done["state"] == "succeeded"
    again = store.complete_worker_task(job["id"], node["id"], result_path="r.json.gz", metrics={}, state="succeeded")
    assert again["_idempotent"] is True
    jobs, total = store.list_worker_tasks(node["id"])
    assert total == 1 and jobs[0]["id"] == job["id"]


def test_manifest_and_sync_state(tmp_path):
    data = tmp_path / "data"
    f = data / "kline_daily" / "date=2024-01-02" / "part.parquet"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"abc")
    m = build_manifest(data)
    assert m["tables"]["kline_daily"]["files"][0]["path"] == "kline_daily/date=2024-01-02/part.parquet"
    assert len(m["revision"]) == 64
    m2 = build_manifest(data)
    assert m2["revision"] == m["revision"]


def test_worker_runtime_mode_persistence(tmp_path):
    worker_runtime.save_runtime_config(mode="worker", cloud_url="https://example.com", data_dir=tmp_path)
    assert worker_runtime.is_worker_mode(tmp_path) is True
    assert worker_runtime.get_runtime_config(tmp_path)["cloud_url"] == "https://example.com"
    with pytest.raises(ValueError):
        worker_runtime.save_runtime_config(mode="worker", cloud_url="", data_dir=tmp_path / "x")


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    monkeypatch.setattr(workers_api, "_STORE", None)
    monkeypatch.setattr(workers_api, "require_management", lambda request: None)
    app = FastAPI()
    app.include_router(workers_api.worker_router)
    app.include_router(workers_api.manage_router)
    app.include_router(workers_api.local_tasks_router)
    return TestClient(app)


def test_worker_http_flow(client, tmp_path):
    r = client.post("/api/workers/register", json={
        "name": "desktop", "app_version": "1", "protocol_version": "1", "platform": "linux",
    })
    assert r.status_code == 200
    reg = r.json()
    headers = {"Authorization": f"Bearer {reg['token']}"}
    assert reg["status"] == "pending"
    assert client.post("/api/workers/tasks/claim", headers=headers, json={}).status_code == 403
    client.post(f"/api/backtest-workers/nodes/{reg['node_id']}/approve")
    f = tmp_path / "kline_daily" / "date=2024-01-02" / "part.parquet"
    f.parent.mkdir(parents=True)
    f.write_bytes(b"parquet")
    hb = client.post("/api/workers/heartbeat", headers=headers, json={
        "app_version": "1", "protocol_version": "1", "platform": "linux", "data_revision": "rev",
    })
    assert hb.status_code == 200 and hb.json()["status"] == "enabled" and hb.json()["protocol_ok"] is True
    # manifest + file download
    m = client.get("/api/workers/data/manifest", headers=headers).json()
    rel = m["tables"]["kline_daily"]["files"][0]["path"]
    assert client.get(f"/api/workers/data/files/{rel}", headers=headers).content == b"parquet"
    # enqueue remote task and claim
    store = workers_api.get_store()
    job = store.create(
        request_key="remote-http", kind="strategy",
        config={"strategy_id": "s", "start": "2024-01-01", "end": "2024-01-05"},
        data_revisions={}, worker_data_revision=m["revision"],
    )
    claim = client.post("/api/workers/tasks/claim", headers=headers, json={"data_revision": m["revision"]})
    assert claim.status_code == 200 and claim.json()["id"] == job["id"]
    stem = {"strategy_id": "s", "start": "2024-01-01", "end": "2024-01-05"}
    payload = gzip.compress(json.dumps({"stats": {"sharpe": 1.1, "total_return": 0.2}, "config": stem}).encode())
    up = client.post(
        f"/api/workers/tasks/{job['id']}/result?success=true",
        headers={**headers, "Content-Type": "application/gzip"}, content=payload,
    )
    assert up.status_code == 200, up.text
    assert store.get(job["id"])["state"] == "succeeded"
    mine = client.get("/api/workers/tasks/mine", headers=headers).json()
    assert mine["total"] == 1 and mine["jobs"][0]["status"] == "succeeded"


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
    first = sync_worker_data(cloud_url="http://testserver", token=token, data_dir=worker_data)
    assert first["downloaded"] == 1
    target = worker_data / rel
    assert target.read_bytes() == b"cloud-data"
    second = sync_worker_data(cloud_url="http://testserver", token=token, data_dir=worker_data)
    assert second["downloaded"] == 0 and second["skipped"] >= 1
    assert (worker_data / "worker" / "sync_state.json").exists()
