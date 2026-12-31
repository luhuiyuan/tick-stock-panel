"""Remote backtest worker API and cloud-side node management."""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel

from app.api.auth import require_management
from app.config import settings
from app.services import preferences
from app.services.backtest_job_store import BacktestJobStore
from app.services.worker_data_sync import (
    current_manifest_revision,
    get_manifest,
    manifest_file_paths,
)
from app.services.worker_runtime import (
    WORKER_PROTOCOL_VERSION,
    get_local_node,
    get_runtime_config,
    get_worker_status,
    save_runtime_config,
)

logger = logging.getLogger(__name__)

worker_router = APIRouter(prefix="/api/workers", tags=["workers"])
manage_router = APIRouter(prefix="/api/backtest-workers", tags=["backtest-workers"])
local_tasks_router = APIRouter(prefix="/api/worker-tasks", tags=["worker-tasks"])

_STORE_LOCK = threading.Lock()
_STORE: BacktestJobStore | None = None
_REGISTER_LOCK = threading.Lock()
_REGISTER_HITS: dict[str, deque[float]] = defaultdict(deque)


def get_store() -> BacktestJobStore:
    global _STORE
    if _STORE is None:
        with _STORE_LOCK:
            if _STORE is None:
                _STORE = BacktestJobStore(settings.data_dir)
    return _STORE


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _machine_key(machine_id: Any) -> str | None:
    """Hash the worker-reported stable machine id; never store the raw value."""
    text = machine_id.strip() if isinstance(machine_id, str) else ""
    if not text or len(text) > 300:
        return None
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _bearer(request: Request) -> str:
    auth = request.headers.get("authorization", "")
    token = auth[len("Bearer "):].strip() if auth.startswith("Bearer ") else ""
    if not token:
        token = (request.headers.get("x-worker-token") or "").strip()
    if not token:
        # WorkBuddy's share gateway strips Authorization; worker clients in
        # sharecode mode pass the token as a query fallback.
        token = (request.query_params.get("worker_token") or "").strip()
    if not token:
        raise HTTPException(401, "缺少 worker token")
    return token


def _worker(request: Request) -> dict[str, Any]:
    token = _bearer(request)
    node = get_store().get_worker_node_by_token_hash(_token_hash(token))
    if node is None:
        raise HTTPException(401, "worker token 无效")
    return node


def _require_ready(node: dict[str, Any], *, allow_disabled: bool = False) -> None:
    if node["status"] == "pending":
        raise HTTPException(403, "节点等待管理员通过")
    if node["status"] == "disabled" and not allow_disabled:
        raise HTTPException(403, "节点已停用")
    if node.get("protocol_version") and node["protocol_version"] != WORKER_PROTOCOL_VERSION:
        raise HTTPException(409, "worker 协议版本不匹配，请升级程序")


class RegisterBody(BaseModel):
    name: str | None = None
    app_version: str | None = None
    protocol_version: str | None = None
    platform: str | None = None
    machine_id: str | None = None


@worker_router.post("/register")
def register_worker(body: RegisterBody, request: Request) -> dict[str, Any]:
    ip = (request.client.host if request.client else "unknown") or "unknown"
    now_ts = time.time()
    with _REGISTER_LOCK:
        hits = _REGISTER_HITS[ip]
        while hits and now_ts - hits[0] > 60.0:
            hits.popleft()
        if len(hits) >= 10:
            raise HTTPException(429, "注册过于频繁，请稍后重试")
        machine_key = _machine_key(body.machine_id)
        existing = (
            get_store().get_worker_node_by_machine_key(machine_key)
            if machine_key else None
        )
        if existing is None:
            pending = [n for n in get_store().list_worker_nodes() if n["status"] == "pending"]
            if len(pending) >= 50:
                raise HTTPException(429, "待通过节点过多，请先在设置页处理")
        hits.append(now_ts)
    raw_token = "tspw_" + secrets.token_urlsafe(32)
    node = get_store().register_worker_node(
        name=body.name or "worker",
        token_hash=_token_hash(raw_token),
        app_version=body.app_version,
        protocol_version=body.protocol_version,
        platform=body.platform,
        machine_key=machine_key,
    )
    return {
        "node_id": node["id"], "token": raw_token, "status": node["status"],
        "reused": existing is not None,
    }


@worker_router.post("/heartbeat")
def worker_heartbeat(request: Request, body: dict[str, Any]) -> dict[str, Any]:
    node = _worker(request)
    store = get_store()
    activity = body.get("activity") if isinstance(body.get("activity"), str) else None
    activity_progress = body.get("activity_progress") if isinstance(body.get("activity_progress"), dict) else None
    raw_instance = body.get("instance_id")
    instance_id = raw_instance.strip()[:64] if isinstance(raw_instance, str) and raw_instance.strip() else None
    task = store.heartbeat_worker(
        node["id"],
        app_version=body.get("app_version"),
        protocol_version=body.get("protocol_version"),
        platform=body.get("platform"),
        data_revision=body.get("data_revision"),
        running_job_id=body.get("running_job_id"),
        progress=body.get("progress") if isinstance(body.get("progress"), list) else None,
        activity=activity[:64] if activity else None,
        activity_progress=activity_progress,
        lock_seconds=90,
        machine_key=_machine_key(body.get("machine_id")),
        instance_id=instance_id,
    )
    updated = store.get_worker_node(node["id"]) or node
    protocol_ok = (body.get("protocol_version") or updated.get("protocol_version")) == WORKER_PROTOCOL_VERSION
    response: dict[str, Any] = {
        "status": updated["status"],
        "protocol_ok": protocol_ok,
        "current_manifest_revision": current_manifest_revision(),
        "task_valid": task.get("task_valid", True),
        "cancel": bool(task.get("cancel", False)),
    }
    if updated.get("status") == "enabled":
        pending = store.pending_reupload_jobs(node["id"])
        if pending:
            response["reupload_jobs"] = pending
    return response


@worker_router.get("/me")
def worker_me(request: Request) -> dict[str, Any]:
    node = _worker(request)
    return {
        "node_id": node["id"], "name": node["name"], "status": node["status"],
        "protocol_version": node.get("protocol_version"), "data_revision": node.get("data_revision"),
        "activity": node.get("activity"), "activity_progress": _decode_activity_progress(node),
    }


def _decode_activity_progress(node: dict[str, Any]) -> dict[str, Any]:
    raw = node.get("activity_progress")
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


@worker_router.get("/data/manifest")
def worker_data_manifest(request: Request) -> dict[str, Any]:
    node = _worker(request)
    _require_ready(node)
    manifest = get_manifest(force=False)
    return manifest


@worker_router.get("/data/files/{rel:path}")
def worker_data_file(rel: str, request: Request) -> FileResponse:
    node = _worker(request)
    _require_ready(node)
    manifest = get_manifest()
    if rel not in manifest_file_paths(manifest):
        raise HTTPException(404, "文件不在同步清单中")
    root = Path(settings.data_dir).resolve()
    target = (root / rel).resolve()
    if not target.is_relative_to(root) or not target.is_file():
        raise HTTPException(404, "文件不存在")
    return FileResponse(target, media_type="application/octet-stream", filename=target.name)


@worker_router.get("/definitions/manifest")
def worker_definition_manifest(request: Request) -> dict[str, Any]:
    node = _worker(request)
    _require_ready(node)
    from app.services.worker_definition_sync import build_definition_manifest

    return build_definition_manifest(settings.data_dir)


@worker_router.get("/definitions/archive")
def worker_definition_archive(request: Request) -> Response:
    node = _worker(request)
    _require_ready(node)
    from app.services import config_backup
    from app.services.worker_definition_sync import DEFINITION_CATEGORIES

    try:
        data, _ = config_backup.build_backup(
            categories=DEFINITION_CATEGORIES, data_dir=Path(settings.data_dir),
        )
    except config_backup.ConfigBackupError as exc:
        raise HTTPException(400, str(exc)) from exc
    return Response(content=data, media_type="application/zip")


@worker_router.post("/tasks/claim")
def worker_claim_task(request: Request, body: dict[str, Any] | None = None) -> dict[str, Any]:
    node = _worker(request)
    _require_ready(node)
    store = get_store()
    store.expire_worker_leases()
    from app.services.remote_jobs import build_claim_task, finalize_remote_job

    body = body or {}
    reported_revision = body.get("data_revision")
    if not isinstance(reported_revision, str) or not reported_revision:
        reported_revision = None
    current_revision = current_manifest_revision() if reported_revision else None
    while True:
        job = store.claim_worker_task(
            node_id=node["id"], lock_seconds=90,
            expected_data_revision=reported_revision,
            current_data_revision=current_revision,
        )
        if job is not None and job.get("_needs_sync"):
            return {
                "needs_sync": True,
                "current_manifest_revision": job.get("current_data_revision") or current_revision or "",
            }
        if job is None:
            return {}
        try:
            task = build_claim_task(store, job)
        except Exception as exc:  # noqa: BLE001
            logger.warning("build remote task failed for %s: %s", job["id"], exc)
            finalize_remote_job(store, job, success=False, error=str(exc))
            continue
        return {
            "id": job["id"], "kind": job["kind"], "config": job["config"],
            "created_at": job.get("created_at"), "started_at": job.get("started_at"),
            "task": task,
        }


def _safe_error(exc: Exception) -> str:
    return str(exc)[:2000]


@worker_router.post("/tasks/{job_id}/signal-detail")
async def worker_upload_signal_detail(job_id: str, request: Request) -> dict[str, Any]:
    node = _worker(request)
    _require_ready(node, allow_disabled=True)
    store = get_store()
    job = store.get_worker_task_for_upload(job_id, node["id"])
    if job is None:
        raise HTTPException(409, "任务不存在或不属于当前 worker")
    target = store.signal_detail_path(job_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".upload")
    size = 0
    try:
        with tmp.open("wb") as fh:
            async for chunk in request.stream():
                size += len(chunk)
                if size > 512 * 1024 * 1024:
                    raise HTTPException(413, "信号明细文件过大")
                fh.write(chunk)
        if size == 0:
            raise HTTPException(400, "信号明细内容为空")
        tmp.replace(target)
    finally:
        tmp.unlink(missing_ok=True)
    return {"ok": True}


@worker_router.post("/tasks/{job_id}/result")
async def worker_upload_result(
    job_id: str, request: Request, success: bool = True,
    data_revision: str | None = None,
) -> dict[str, Any]:
    node = _worker(request)
    _require_ready(node, allow_disabled=True)
    store = get_store()
    reported_revision = data_revision[:128] if isinstance(data_revision, str) and data_revision else None
    job = store.get_worker_task_for_upload(job_id, node["id"])
    if job is None:
        raise HTTPException(409, "任务不存在或不属于当前 worker")
    if job.get("_idempotent"):
        return {"ok": True, "idempotent": True}
    from app.services.remote_jobs import finalize_remote_job

    if not success:
        try:
            payload = json.loads((await request.body()).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            payload = {}
        error = str(payload.get("error") or "worker 执行失败")[:2000]
        updated = finalize_remote_job(
            store, job, success=False, error=error, data_revision=reported_revision,
        )
        if updated is None:
            raise HTTPException(409, "任务状态已变化")
        return {"ok": True}

    import gzip as _gzip

    tmp_upload = store.results_dir / f"{job_id}.worker-upload.tmp"
    size = 0
    try:
        with tmp_upload.open("wb") as fh:
            async for chunk in request.stream():
                size += len(chunk)
                if size > 256 * 1024 * 1024:
                    raise HTTPException(413, "结果文件过大")
                fh.write(chunk)
        if size == 0:
            raise HTTPException(400, "结果内容为空")
        try:
            with tmp_upload.open("rb") as fh:
                magic = fh.read(2)
            if magic == b"\x1f\x8b":
                with _gzip.open(tmp_upload, "rb") as fh:
                    decoded = fh.read(1024 * 1024 * 1024 + 1)
            else:
                decoded = tmp_upload.read_bytes()
            if len(decoded) > 1024 * 1024 * 1024:
                raise HTTPException(413, "结果解压后过大")
            result = json.loads(decoded.decode("utf-8"))
            if not isinstance(result, dict):
                raise ValueError("结果必须是 JSON 对象")
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(400, f"结果解析失败: {_safe_error(exc)}") from exc
    finally:
        tmp_upload.unlink(missing_ok=True)
    updated = finalize_remote_job(
        store, job, success=True, result=result, data_revision=reported_revision,
    )
    if updated is None:
        raise HTTPException(409, "任务已取消或不属于当前 worker")
    return {"ok": True, "status": updated.get("state")}


@worker_router.post("/tasks/{job_id}/reupload-status")
def worker_reupload_status(job_id: str, request: Request, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """worker 无法重新上传结果（本机无快照/云端拒绝）时回报原因并清理请求。"""
    node = _worker(request)
    _require_ready(node, allow_disabled=True)
    body = body or {}
    error = None if body.get("ok") is True else str(body.get("error") or "worker 无法重新上传结果")[:500]
    updated = get_store().finish_reupload_request(job_id, node["id"], error=error)
    if updated is None:
        raise HTTPException(409, "任务不存在或未请求重新上传")
    return {"ok": True}


@worker_router.get("/tasks/mine")
def worker_my_tasks(
    request: Request,
    kind: str | None = None,
    status: str | None = None,
    strategy: str | None = None,
    date_from: str | None = None,
    date_to: str | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    node = _worker(request)
    _require_ready(node, allow_disabled=True)
    from app.api.backtest_jobs import JOB_STATUS_KEYS, _public_job, _strategy_names
    from app.services.backtest_job_store import AGENT_RESEARCH_KIND

    store = get_store()
    names = _strategy_names(request)
    jobs, total = store.list_page(
        kind=kind, status=status, strategy=strategy,
        date_from=date_from, date_to=date_to,
        limit=limit, offset=offset, names=names, worker_id=node["id"],
    )
    executors = store.worker_executors_for_jobs([j["id"] for j in jobs])
    counts = store.job_status_counts(
        kind=kind, strategy=strategy, date_from=date_from, date_to=date_to,
        names=names, worker_id=node["id"],
    )
    stats = {state: int(counts.get(state, 0)) for state in JOB_STATUS_KEYS}
    for state, count in counts.items():
        if state not in stats:
            stats[state] = int(count)
    stats["total"] = sum(int(count) for count in counts.values())
    from app.api.backtest_jobs import _executor_payload

    return {
        "jobs": [
            _public_job(j, names, _executor_payload(j, executors.get(j["id"])))
            for j in jobs
            if j["kind"] != AGENT_RESEARCH_KIND
        ],
        "total": total,
        "stats": stats,
    }


@worker_router.get("/tasks/{job_id}")
def worker_task_detail(job_id: str, request: Request) -> dict[str, Any]:
    node = _worker(request)
    _require_ready(node, allow_disabled=True)
    from app.api.backtest_jobs import _public_job, _strategy_names
    from app.services.backtest_job_store import AGENT_RESEARCH_KIND

    job = get_store().get(job_id)
    if not job or job["kind"] == AGENT_RESEARCH_KIND or job.get("worker_id") != node["id"]:
        raise HTTPException(404, "任务不存在")
    return {**_public_job(job, _strategy_names(request)), "progress": job.get("progress") or []}


@worker_router.get("/tasks/{job_id}/result")
def worker_task_result(job_id: str, request: Request) -> Response:
    node = _worker(request)
    _require_ready(node, allow_disabled=True)
    from app.services.backtest_job_store import AGENT_RESEARCH_KIND

    store = get_store()
    job = store.get(job_id)
    if not job or job["kind"] == AGENT_RESEARCH_KIND or job.get("worker_id") != node["id"]:
        raise HTTPException(404, "任务不存在")
    if job["state"] != "succeeded":
        raise HTTPException(409, f"任务尚未成功完成 (状态: {job['state']})")
    result = store.read_result(job_id)
    if result is None:
        raise HTTPException(404, "结果存档不存在")
    payload = json.dumps(result, ensure_ascii=False, default=str).encode("utf-8")
    return Response(content=payload, media_type="application/json")


# ── Cloud management API ───────────────────────────────────────────────

class SettingsBody(BaseModel):
    enabled: bool


class RuntimeBody(BaseModel):
    mode: str
    cloud_url: str | None = None
    sharecode: str | None = None


def _public_node(node: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in node.items() if k not in ("token_hash", "machine_key", "instance_id")}
    machine_key = node.get("machine_key")
    out["machine_fingerprint"] = machine_key[:12] if isinstance(machine_key, str) and machine_key else None
    last = node.get("last_seen_at")
    offline = True
    if last:
        try:
            offline = (datetime.now(UTC) - datetime.fromisoformat(last)).total_seconds() > 45
        except ValueError:
            offline = True
    out["online"] = not offline
    out["protocol_ok"] = node.get("protocol_version") == WORKER_PROTOCOL_VERSION
    out["activity_progress"] = _decode_activity_progress(node)
    return out


@manage_router.get("/nodes")
def list_nodes() -> dict[str, Any]:
    try:
        get_store().expire_worker_leases()
    except Exception:
        logger.exception("expire remote tasks failed")
    current = current_manifest_revision()
    nodes = [_public_node(n) for n in get_store().list_worker_nodes()]
    for n in nodes:
        n["data_revision_matches"] = bool(n.get("data_revision") and n["data_revision"] == current)
    return {"nodes": nodes, "current_manifest_revision": current}


@manage_router.post("/nodes/{node_id}/approve")
def approve_node(node_id: str, request: Request) -> dict[str, Any]:
    require_management(request)
    if not get_store().approve_worker_node(node_id):
        raise HTTPException(404, "节点不存在或已处理")
    return {"ok": True}


@manage_router.post("/nodes/{node_id}/enable")
def enable_node(node_id: str, request: Request) -> dict[str, Any]:
    require_management(request)
    if not get_store().set_worker_node_status(node_id, "enabled"):
        raise HTTPException(404, "节点不存在")
    return {"ok": True}


@manage_router.post("/nodes/{node_id}/disable")
def disable_node(node_id: str, request: Request) -> dict[str, Any]:
    require_management(request)
    if not get_store().set_worker_node_status(node_id, "disabled"):
        raise HTTPException(404, "节点不存在")
    return {"ok": True}


@manage_router.delete("/nodes/{node_id}")
def delete_node(node_id: str, request: Request) -> dict[str, Any]:
    require_management(request)
    if not get_store().delete_worker_node(node_id):
        raise HTTPException(404, "节点不存在")
    return {"ok": True}


@manage_router.post("/nodes/{node_id}/reset-token")
def reset_node_token(node_id: str, request: Request) -> dict[str, Any]:
    require_management(request)
    if get_store().get_worker_node(node_id) is None:
        raise HTTPException(404, "节点不存在")
    raw = "tspw_" + secrets.token_urlsafe(32)
    get_store().reset_worker_token(node_id, _token_hash(raw))
    return {"ok": True, "token": raw}


@manage_router.get("/settings")
def get_remote_settings() -> dict[str, Any]:
    return {"allow_local_strategy_backtest": preferences.get_local_strategy_backtest_enabled()}


@manage_router.put("/settings")
def put_remote_settings_route(body: SettingsBody, request: Request) -> dict[str, Any]:
    require_management(request)
    enabled = preferences.set_local_strategy_backtest_enabled(body.enabled)
    return {"allow_local_strategy_backtest": enabled}


@manage_router.get("/runtime")
def get_runtime_state() -> dict[str, Any]:
    cfg = get_runtime_config()
    return {
        **cfg,
        "allow_local_strategy_backtest": preferences.get_local_strategy_backtest_enabled(),
        "worker": get_worker_status() if cfg["mode"] == "worker" else get_local_node(),
    }


@manage_router.put("/runtime")
def put_runtime_state(body: RuntimeBody, request: Request) -> dict[str, Any]:
    require_management(request)
    try:
        return save_runtime_config(mode=body.mode, cloud_url=body.cloud_url, sharecode=body.sharecode)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


def _worker_cloud_proxy(path: str, params: dict[str, Any] | None = None):
    """Forward a read-only request to the cloud using this worker's credential."""
    import httpx

    cfg = get_runtime_config()
    if cfg["mode"] != "worker" or not cfg["cloud_url"]:
        raise HTTPException(409, "当前不是 worker 模式或未配置云端地址")
    creds_path = Path(settings.data_dir).resolve() / "worker" / "credentials.json"
    try:
        token = json.loads(creds_path.read_text(encoding="utf-8")).get("token")
    except (OSError, json.JSONDecodeError):
        token = None
    if not token:
        raise HTTPException(409, "worker 尚未注册到云端")
    q = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    headers = {"Authorization": f"Bearer {token}", "X-Worker-Token": token}
    if cfg.get("sharecode"):
        q["sharecode"] = cfg["sharecode"]
        q["worker_token"] = token
    try:
        resp = httpx.get(
            f"{cfg['cloud_url'].rstrip('/')}{path}",
            params=q, headers=headers, timeout=30.0,
        )
    except Exception as exc:
        raise HTTPException(502, f"读取云端任务失败: {exc}") from exc
    if resp.status_code >= 400:
        try:
            detail = resp.json().get("detail") or f"云端返回 {resp.status_code}"
        except Exception:
            detail = resp.text or f"云端返回 {resp.status_code}"
        raise HTTPException(resp.status_code, str(detail))
    content_type = resp.headers.get("content-type", "")
    if path.startswith("/api/") and "json" not in content_type.lower():
        raise HTTPException(
            502,
            "云端尚未升级或接口不可用，请先将云端 TSP 升级到同一版本并重启后重试（云端返回了非 JSON 响应）",
        )
    return resp


def proxy_worker_cloud_get(path: str, params: dict[str, Any] | None = None) -> Response:
    resp = _worker_cloud_proxy(path, params)
    return Response(
        content=resp.content,
        media_type=resp.headers.get("content-type", "application/json"),
    )


@local_tasks_router.get("/list")
def local_worker_tasks(limit: int = 50, offset: int = 0) -> dict[str, Any]:
    """Panel-authenticated proxy used by worker-mode backtest-tasks page."""
    resp = _worker_cloud_proxy("/api/workers/tasks/mine", {"limit": limit, "offset": offset})
    return resp.json()
