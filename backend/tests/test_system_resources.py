"""服务器资源快照 /api/system/resources 的字段与容器口径。"""
from __future__ import annotations

from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api import routes as routes_api
from app.services import resource_history as rh
from app.services import system_resources as sr


def test_system_resources_endpoint_shape(tmp_path):
    app = FastAPI()
    app.include_router(routes_api.router)
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    body = TestClient(app).get("/api/system/resources").json()

    cpu = body["cpu"]
    assert 0 <= cpu["percent"] <= 100
    assert cpu["count"] >= 1
    assert 0 <= cpu["process_percent"] <= 100
    mem = body["memory"]
    assert 0 <= mem["percent"] <= 100
    assert mem["total_bytes"] > 0 and mem["used_bytes"] >= 0
    assert mem["anon_bytes"] >= 0 and mem["file_cache_bytes"] >= 0
    assert 0 <= mem["cgroup_percent"] <= 100
    history = body["history"]
    assert history["window_seconds"] == 1800
    assert history["step_seconds"] == 5
    assert len(history["t"]) == len(history["cpu"]) == len(history["mem"]) == len(history["cache"])
    assert mem["process_rss_bytes"] > 0
    disk = body["disk"]
    assert disk["path"] == str(tmp_path)
    assert disk["total_bytes"] > 0 and disk["used_bytes"] >= 0
    assert 0 <= disk["percent"] <= 100
    assert body["uptime_seconds"] >= 0
    assert body["pid"] > 0


def test_memory_percent_prefers_container_budget(monkeypatch):
    monkeypatch.setattr(
        sr, "memory_budget",
        lambda _vm=None: SimpleNamespace(total_bytes=8 * 1024**3, available_bytes=2 * 1024**3),
    )
    monkeypatch.setattr(
        rh, "cgroup_memory_breakdown",
        lambda: (4 * 1024**3, 2 * 1024**3, 8 * 1024**3),
    )
    snap = sr.system_resources_snapshot(None)
    mem = snap["memory"]
    assert mem["total_bytes"] == 8 * 1024**3
    # used_bytes 仍为 memory.current (含可回收缓存), percent 改口径为 anon 实际占用
    assert mem["used_bytes"] == 6 * 1024**3
    assert mem["anon_bytes"] == 4 * 1024**3
    assert mem["file_cache_bytes"] == 2 * 1024**3
    assert mem["percent"] == 50.0
    assert mem["cgroup_percent"] == 75.0


def test_memory_percent_falls_back_to_cgroup_current_without_breakdown(monkeypatch):
    monkeypatch.setattr(
        sr, "memory_budget",
        lambda _vm=None: SimpleNamespace(total_bytes=8 * 1024**3, available_bytes=2 * 1024**3),
    )
    monkeypatch.setattr(rh, "cgroup_memory_breakdown", lambda: None)
    snap = sr.system_resources_snapshot(None)
    mem = snap["memory"]
    assert mem["anon_bytes"] == 6 * 1024**3
    assert mem["file_cache_bytes"] == 0
    assert mem["percent"] == 75.0
    assert mem["cgroup_percent"] == 75.0


def test_cpu_quota_cores_from_cgroup(monkeypatch, tmp_path):
    quota = tmp_path / "cpu.max"
    quota.write_text("250000 100000\n", encoding="utf-8")
    monkeypatch.setattr(rh, "_cgroup_dirs", lambda: [tmp_path])
    assert sr._cpu_quota_cores() == 2.5

    quota.write_text("max 100000\n", encoding="utf-8")
    assert sr._cpu_quota_cores() is None


def test_cpu_quota_uses_ancestor_limit_when_leaf_unlimited(monkeypatch, tmp_path):
    leaf = tmp_path / "init.scope"
    leaf.mkdir()
    (leaf / "cpu.max").write_text("max 100000\n", encoding="utf-8")
    (tmp_path / "cpu.max").write_text("400000 100000\n", encoding="utf-8")
    monkeypatch.setattr(rh, "_cgroup_dirs", lambda: [leaf, tmp_path])
    assert rh.cpu_quota_cores() == 4.0


def test_memory_breakdown_uses_ancestor_limit(monkeypatch, tmp_path):
    leaf = tmp_path / "init.scope"
    leaf.mkdir()
    (leaf / "memory.max").write_text("max\n", encoding="utf-8")
    (leaf / "memory.stat").write_text("anon 4096\nfile 2048\n", encoding="utf-8")
    (tmp_path / "memory.max").write_text(str(16384), encoding="utf-8")
    monkeypatch.setattr(rh, "_cgroup_dirs", lambda: [leaf, tmp_path])
    assert rh.cgroup_memory_breakdown() == (4096, 2048, 16384)
    assert rh.cgroup_memory_limit_bytes() == 16384


def test_disk_snapshot_missing_path_does_not_raise(tmp_path):
    snap = sr._disk_snapshot(tmp_path / "not-created" / "deep")
    assert snap["path"].endswith("deep")
    assert snap["percent"] is None or 0 <= snap["percent"] <= 100
