"""Tests for the persistent async backtest job store (no HTTP/worker needed)."""
from __future__ import annotations

import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from app.services.backtest_job_store import (
    ACTIVE,
    BacktestJobError,
    BacktestJobStore,
)


@pytest.fixture()
def store(tmp_path: Path) -> BacktestJobStore:
    return BacktestJobStore(tmp_path, max_jobs=5, max_age_days=30)


def _cfg(strategy: str = "s1", start: str = "2026-01-01", end: str = "2026-03-01") -> dict:
    return {"strategy_id": strategy, "start": start, "end": end, "mode": "position"}


def test_create_and_idempotency(store: BacktestJobStore):
    a = store.create(request_key="bt_k1", kind="strategy", config=_cfg())
    assert a["state"] == "queued"
    assert a["id"]
    b = store.create(request_key="bt_k1", kind="strategy", config=_cfg())
    assert b["id"] == a["id"], "same request_key must be idempotent"
    c = store.create(request_key="bt_k2", kind="strategy", config=_cfg())
    assert c["id"] != a["id"]


def test_bad_kind(store: BacktestJobStore):
    with pytest.raises(BacktestJobError) as exc:
        store.create(request_key="x", kind="bogus", config=_cfg())
    assert exc.value.code == "BAD_KIND"


@pytest.mark.parametrize("kind", ["strategy", "robust_optimize", "walkforward"])
def test_state_flow_per_kind(store: BacktestJobStore, kind: str):
    job = store.create(request_key=f"{kind}_k", kind=kind, config=_cfg())
    jid = job["id"]
    claimed = store.next_queued()
    assert claimed["id"] == jid
    assert claimed["state"] == "running"
    assert claimed["started_at"]
    # progress accumulates raw messages (kind-agnostic)
    store.append_progress(jid, [{"type": "p", "done": 1}, {"type": "p", "done": 2}])
    store.append_progress(jid, [{"type": "p", "done": 3}])
    assert len(store.get(jid)["progress"]) == 3
    result = store.write_result(jid, {"stats": {"total_return": 0.1}, "results": []})
    assert result.startswith("results/")
    with store.transaction(jid) as data:
        data["state"] = "succeeded"
        data["result_path"] = result
        data["finished_at"] = datetime.now(UTC).isoformat()
        data["duration_ms"] = 1234
    done = store.get(jid)
    assert done["state"] == "succeeded"
    assert done["duration_ms"] == 1234
    assert store.read_result(jid)["stats"]["total_return"] == 0.1
    assert store.next_queued() is None


def test_cancel_intent(store: BacktestJobStore):
    # queued job cancels straight to terminal (never claimed by owner)
    job = store.create(request_key="k", kind="strategy", config=_cfg())
    jid = job["id"]
    assert store.mark_cancel_requested(jid) is True
    assert store.get(jid)["state"] == "cancelled"
    assert store.next_queued() is None  # not left stuck in cancelling
    assert store.mark_cancel_requested(jid) is False  # terminal

    # running job goes to cancelling and waits for worker
    job2 = store.create(request_key="k2", kind="strategy", config=_cfg())
    store.next_queued()  # -> running
    assert store.mark_cancel_requested(job2["id"]) is True
    assert store.get(job2["id"])["state"] == "cancelling"


def test_recover_interrupted(store: BacktestJobStore):
    a = store.create(request_key="k1", kind="strategy", config=_cfg())
    b = store.create(request_key="k2", kind="robust_optimize", config=_cfg())
    store.next_queued()  # a -> running
    with store.transaction(b["id"]) as data:
        data["state"] = "running"
    n = store.recover_interrupted()
    assert n == 2
    assert store.get(a["id"])["state"] == "interrupted"
    assert store.get(b["id"])["state"] == "interrupted"
    assert "error" in store.get(a["id"])


def test_list_filters(store: BacktestJobStore):
    store.create(request_key="k1", kind="strategy", config=_cfg("alpha_bot"))
    store.create(request_key="k2", kind="robust_optimize", config=_cfg("beta_bot"))
    store.create(request_key="k3", kind="walkforward", config=_cfg("beta_bot", "2026-06-01", "2026-09-01"))
    assert len(store.list(kind="strategy")) == 1
    assert len(store.list(strategy="beta")) == 2
    assert len(store.list(date_from="2026-05-01")) == 1, "job whose end < date_from excluded"
    assert len(store.list(date_to="2026-04-01")) == 2, "job whose start > date_to excluded"
    assert len(store.list(status="queued")) == 3


def test_delete_removes_result_file(store: BacktestJobStore):
    job = store.create(request_key="k", kind="strategy", config=_cfg())
    jid = job["id"]
    store.write_result(jid, {"x": 1})
    path = store.result_path(jid)
    assert path.exists()
    assert store.delete(jid) is True
    assert not path.exists()
    assert store.get(jid) is None
    assert store.delete(jid) is False


def test_cleanup_by_count_and_age(store: BacktestJobStore):
    # max_jobs=5: create 7 jobs, cleanup keeps newest 5
    for i in range(7):
        store.create(request_key=f"k{i}", kind="strategy", config=_cfg())
    removed = store.cleanup()
    assert removed == 2
    assert len(store.list()) == 5
    # inject an old row beyond age and verify removal
    old = (datetime.now(UTC) - timedelta(days=40)).isoformat()
    with store.connection() as conn:
        conn.execute("UPDATE jobs SET created_at=? WHERE id=?", (old, store.list()[0]["id"]))
    assert store.cleanup() == 1


def test_cleanup_removes_signal_detail_file(store: BacktestJobStore):
    jobs = [store.create(request_key=f"k{i}", kind="strategy", config=_cfg()) for i in range(7)]
    evicted, kept = jobs[0]["id"], jobs[2]["id"]
    for jid in (evicted, kept):
        store.write_result(jid, {"x": 1})
        store.signal_detail_path(jid).write_bytes(b"events")
    assert store.cleanup() == 2
    assert not store.result_path(evicted).exists()
    assert not store.signal_detail_path(evicted).exists()
    assert store.signal_detail_path(kept).exists(), "保留任务的明细不能被误删"


def test_result_corrupt_returns_none(store: BacktestJobStore):
    job = store.create(request_key="k", kind="strategy", config=_cfg())
    jid = job["id"]
    store.write_result(jid, {"x": 1})
    path = store.result_path(jid)
    with gzip.open(path, "wb") as fh:
        fh.write(b"not json")
    assert store.read_result(jid) is None


def test_active_and_terminal_sets():
    assert {"queued", "running", "cancelling"} == ACTIVE
    assert "interrupted" not in ACTIVE
