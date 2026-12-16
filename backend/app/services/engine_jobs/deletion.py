"""Permanently remove one finished engine task and the capture it published."""

from __future__ import annotations

import shutil
from pathlib import Path

from tivelo_contracts.artifacts import SnapshotBundle
from tivelo_contracts.errors import ErrorCode, TiveloError

from app.services.research_publications import unpublish

from .preparation import engine
from .storage import TERMINAL, JobError


def _released_bytes(path: Path) -> int:
    if not path.is_dir():
        return 0
    return sum(item.stat().st_size for item in path.rglob("*") if item.is_file())


def _snapshot_ids(store, plan, state) -> list[str]:
    """Snapshot ids under the task, read from each capture's published bundle."""
    found: list[str] = []
    for locked in plan.inputs:
        if locked.preparation is None:
            continue
        node_id = locked.request.node_id
        artifact = (state["nodes"].get(f"{node_id}.snapshot") or {}).get("artifact")
        if not artifact:
            continue
        try:
            bundle = SnapshotBundle.model_validate_json(
                store.path(artifact["path"], "bundle.json").read_bytes()
            )
        except (OSError, ValueError):
            continue
        found.append(bundle.snapshot.snapshot_id)
    return found


def delete_job(store, job_id: str) -> dict:
    """Drop the snapshot from the data index, withdraw the research publication,
    remove the task artifacts directory, then the task row."""
    state = store.get(job_id)
    if state.get("status") not in TERMINAL:
        raise JobError("STATE_CONFLICT", "任务仍在运行，请先取消并等待停止后再删除")
    plan = store.plan(job_id)
    snapshots = _snapshot_ids(store, plan, state)
    data = engine(store).store
    for snapshot_id in snapshots:
        try:
            data.delete_snapshot(snapshot_id)
        except TiveloError as exc:
            if exc.code == ErrorCode.SNAPSHOT_NOT_FOUND:
                continue
            if exc.code == ErrorCode.REFERENCED_ARTIFACT:
                raise JobError("STATE_CONFLICT", "快照正在被读取，请等待研究任务结束后再删除") from exc
            raise
    unpublished = unpublish(store.data_dir, job_id=job_id)
    directory = store.path("jobs", job_id)
    released = _released_bytes(directory)
    if directory.is_dir():
        shutil.rmtree(directory)
    store.delete(job_id)
    return {
        "deleted": job_id,
        "snapshots": snapshots,
        "unpublished": unpublished,
        "released_bytes": released,
    }
