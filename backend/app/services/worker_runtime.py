"""Worker-mode configuration, node identity and background execution loop.

Only active when DATA_DIR/worker/mode.json says ``worker``.  The loop is
intentionally single-task/single-thread: register -> heartbeat -> sync ->
claim one strategy job -> execute -> upload result.
"""
from __future__ import annotations

import gzip
import json
import logging
import platform
import socket
import sys
import threading
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, urlsplit

from app import __version__
from app.config import settings
from app.services.fs_utils import atomic_write_text
from app.services.worker_data_sync import (
    build_worker_url,
    local_data_revision,
    sync_worker_data,
)
from app.services.worker_definition_sync import sync_worker_definitions

logger = logging.getLogger(__name__)

WORKER_PROTOCOL_VERSION = "1"
HEARTBEAT_SECONDS = 10
LOCK_SECONDS = 90
POLL_SECONDS = 3
# 空闲时最多每 180 秒合并同步一次今日分区；任务领取前由 claim 网关强制校验新鲜度。
DATA_MANIFEST_CHECK_SECONDS = 180.0
# 本地文件截断/删除审计周期；使用 os.scandir 目录项缓存，避免逐文件 Path.stat。
DATA_LOCAL_AUDIT_SECONDS = 300.0
_STOP = threading.Event()
_THREAD: threading.Thread | None = None
_STATUS_LOCK = threading.Lock()
_STATUS: dict[str, Any] = {}
_INFLIGHT_CANCEL: threading.Event | None = None
# 每次进程启动生成一次；云端据此识别同一节点上的 worker 是否重启。
_INSTANCE_ID = uuid.uuid4().hex


def _worker_dir(data_dir: Path | str | None = None) -> Path:
    return Path(data_dir or settings.data_dir).resolve() / "worker"


def _os_machine_id() -> str:
    """Best-effort stable machine identifier from the host OS (no network)."""
    if sys.platform == "win32":
        try:
            import winreg

            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography") as key:
                value, _ = winreg.QueryValueEx(key, "MachineGuid")
            raw = str(value).strip().lower()
            if raw:
                return f"win:{raw}"
        except OSError:
            pass
    else:
        for candidate in (Path("/etc/machine-id"), Path("/var/lib/dbus/machine-id")):
            try:
                raw = candidate.read_text(encoding="utf-8").strip().lower()
            except OSError:
                continue
            if raw:
                return f"{sys.platform}:{raw}"
    return ""


def get_machine_id(data_dir: Path | str | None = None) -> str:
    """Stable identity for this machine, persisted as a fallback in DATA_DIR."""
    os_id = _os_machine_id()
    if os_id:
        return os_id
    root = Path(data_dir or settings.data_dir).resolve()
    path = _worker_dir(root) / "machine_id"
    try:
        saved = path.read_text(encoding="utf-8").strip()
    except OSError:
        saved = ""
    if saved:
        return saved
    value = "file:" + uuid.uuid4().hex
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, value + "\n", mode=0o600)
    return value


def _mode_path(data_dir: Path | str | None = None) -> Path:
    return _worker_dir(data_dir) / "mode.json"


def _node_path(data_dir: Path | str | None = None) -> Path:
    return _worker_dir(data_dir) / "node.json"


def _credentials_path(data_dir: Path | str | None = None) -> Path:
    return _worker_dir(data_dir) / "credentials.json"


def _status_path(data_dir: Path | str | None = None) -> Path:
    return _worker_dir(data_dir) / "status.json"


def normalize_cloud_target(cloud_url: str | None, sharecode: str | None = None) -> tuple[str, str]:
    """Split a pasted WorkBuddy share link into base URL + share code.

    ``cloud_url`` may be a plain base URL or a full share link such as
    ``https://xxx.app.workbuddy.host/?sharecode=abc``.  The returned base URL
    never contains a query string; the share code is stored separately and
    appended to every worker request by :func:`build_worker_url`.
    """
    raw = str(cloud_url).strip() if isinstance(cloud_url, str) else ""
    code = str(sharecode).strip() if isinstance(sharecode, str) else ""
    if not raw:
        return "", code
    parts = urlsplit(raw)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ValueError("云端地址必须以 http:// 或 https:// 开头")
    query = dict(parse_qsl(parts.query, keep_blank_values=True))
    url_code = str(query.get("sharecode") or "").strip()
    if url_code:
        code = url_code
    base = f"{parts.scheme}://{parts.netloc}{parts.path}".rstrip("/")
    return base, code


def get_runtime_config(data_dir: Path | str | None = None) -> dict[str, Any]:
    path = _mode_path(data_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw = {}
    mode = raw.get("mode") if isinstance(raw, dict) else None
    try:
        cloud_url, sharecode = normalize_cloud_target(
            raw.get("cloud_url") if isinstance(raw, dict) else None,
            raw.get("sharecode") if isinstance(raw, dict) else None,
        )
    except ValueError:
        cloud_url, sharecode = "", ""
    return {
        "mode": mode if mode in ("cloud", "worker") else "cloud",
        "cloud_url": cloud_url,
        "sharecode": sharecode,
    }


def save_runtime_config(
    *, mode: str, cloud_url: str | None = None, sharecode: str | None = None,
    data_dir: Path | str | None = None,
) -> dict[str, Any]:
    if mode not in ("cloud", "worker"):
        raise ValueError("mode 必须是 cloud 或 worker")
    current = get_runtime_config(data_dir)
    raw_url = cloud_url if cloud_url is not None else current.get("cloud_url") or ""
    if sharecode is not None:
        raw_code = sharecode
    elif cloud_url is None:
        raw_code = current.get("sharecode") or ""
    else:
        raw_code = ""
    url, code = normalize_cloud_target(raw_url, raw_code)
    if mode == "worker" and not url:
        raise ValueError("worker 模式需要填写云端地址")
    path = _mode_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps({
        "mode": mode, "cloud_url": url, "sharecode": code,
    }, ensure_ascii=False, indent=2))
    return {"mode": mode, "cloud_url": url, "sharecode": code, "restart_required": True}


def is_worker_mode(data_dir: Path | str | None = None) -> bool:
    return get_runtime_config(data_dir)["mode"] == "worker"


def _read_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def get_local_node(data_dir: Path | str | None = None) -> dict[str, Any]:
    node = _read_json(_node_path(data_dir))
    creds = _read_json(_credentials_path(data_dir))
    if not isinstance(node, dict):
        node = {}
    if not isinstance(creds, dict):
        creds = {}
    return {
        "node_id": node.get("node_id") or creds.get("node_id"),
        "name": node.get("name") or socket.gethostname(),
        "cloud_url": node.get("cloud_url"),
        "sharecode": node.get("sharecode") or "",
        "has_token": bool(creds.get("token")),
    }


def _save_node_identity(data_dir: Path, *, node_id: str, name: str, cloud_url: str, token: str, sharecode: str = "") -> None:
    _worker_dir(data_dir).mkdir(parents=True, exist_ok=True)
    atomic_write_text(_node_path(data_dir), json.dumps({
        "node_id": node_id, "name": name, "cloud_url": cloud_url, "sharecode": sharecode,
    }, ensure_ascii=False, indent=2))
    atomic_write_text(_credentials_path(data_dir), json.dumps({
        "node_id": node_id, "token": token,
    }, ensure_ascii=False, indent=2), mode=0o600)


def _set_status(data_dir: Path, **updates: Any) -> dict[str, Any]:
    global _STATUS
    with _STATUS_LOCK:
        _STATUS = {**_STATUS, **updates, "updated_at": time.time()}
        payload = dict(_STATUS)
    try:
        atomic_write_text(_status_path(data_dir), json.dumps(payload, ensure_ascii=False, indent=2))
    except OSError:
        logger.debug("write worker status failed", exc_info=True)
    return payload


def get_worker_status(data_dir: Path | str | None = None) -> dict[str, Any]:
    root = Path(data_dir or settings.data_dir).resolve()
    with _STATUS_LOCK:
        status = dict(_STATUS)
    if not status:
        status = _read_json(_status_path(root))
    sync_state = _read_json(root / "worker" / "sync_state.json")
    node = get_local_node(root)
    return {
        **node,
        **status,
        "mode": get_runtime_config(root)["mode"],
        "cloud_url": get_runtime_config(root)["cloud_url"] or node.get("cloud_url") or "",
        "sharecode": get_runtime_config(root)["sharecode"] or node.get("sharecode") or "",
        "data_revision": status.get("data_revision") or sync_state.get("revision") or local_data_revision(root),
        "sync_files": len(sync_state.get("files") or {}) if isinstance(sync_state.get("files"), dict) else 0,
        "activity": status.get("activity") or "idle",
        "activity_progress": status.get("activity_progress") if isinstance(status.get("activity_progress"), dict) else {},
    }


class WorkerCloudClient:
    def __init__(self, cloud_url: str, token: str | None = None, sharecode: str | None = None) -> None:
        import httpx

        self.base = cloud_url.rstrip("/")
        self.token = token
        self.sharecode = (sharecode or "").strip()
        self.http = httpx.Client(timeout=httpx.Timeout(60.0, connect=10.0))

    def close(self) -> None:
        self.http.close()

    def headers(self) -> dict[str, str]:
        if not self.token:
            return {}
        # Authorization is the normal channel; X-Worker-Token is read by the
        # backend as a fallback for reverse proxies that strip Authorization.
        return {"Authorization": f"Bearer {self.token}", "X-Worker-Token": self.token}

    def url(self, path: str) -> str:
        return build_worker_url(self.base, path, self.sharecode, self.token)

    def post(self, path: str, payload: dict[str, Any] | None = None) -> dict[str, Any]:
        resp = self.http.post(self.url(path), json=payload or {}, headers=self.headers())
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    def get(self, path: str) -> dict[str, Any]:
        resp = self.http.get(self.url(path), headers=self.headers())
        resp.raise_for_status()
        return resp.json() if resp.content else {}


def _post_heartbeat(
    client: WorkerCloudClient, data_dir: Path, *,
    activity: str, activity_progress: dict[str, Any] | None = None,
    running_job_id: str | None = None,
    progress: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "data_revision": local_data_revision(data_dir),
        "app_version": __version__,
        "protocol_version": WORKER_PROTOCOL_VERSION,
        "platform": f"{platform.system()} {platform.release()}",
        "activity": activity,
        "activity_progress": activity_progress or {},
        "machine_id": get_machine_id(data_dir),
        "instance_id": _INSTANCE_ID,
    }
    if running_job_id:
        payload["running_job_id"] = running_job_id
    if progress:
        payload["progress"] = progress
    resp = client.post("/api/workers/heartbeat", payload)
    _set_status(
        data_dir,
        last_seen_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        activity=activity,
        activity_progress=activity_progress or {},
    )
    return resp


def _summarize_progress(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {"phase": "running", "detail": str(payload)[:300]}

    def _num(value: Any) -> float | None:
        return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None

    current = next(
        (_num(payload.get(key)) for key in ("current", "day", "done", "processed") if _num(payload.get(key)) is not None),
        None,
    )
    total = next(
        (_num(payload.get(key)) for key in ("total", "days", "count") if _num(payload.get(key)) is not None),
        None,
    )
    percent = _num(payload.get("percent"))
    if percent is None and current is not None and total and total > 0:
        percent = round(current * 100.0 / total, 1)
    detail = next(
        (payload.get(key) for key in ("date", "stage", "message", "step", "detail") if payload.get(key) not in (None, "")),
        "",
    )
    out: dict[str, Any] = {"phase": str(payload.get("phase") or payload.get("stage") or "running")}
    if current is not None:
        out["current"] = int(current) if current.is_integer() else current
    if total is not None:
        out["total"] = int(total) if total.is_integer() else total
    if percent is not None:
        out["percent"] = percent
    out["detail"] = str(detail)[:300]
    return out


def _sync_with_heartbeat(
    client: WorkerCloudClient, data_dir: Path, *,
    cloud_url: str, token: str, sharecode: str, manifest: dict[str, Any],
    verify_local: bool = True,
) -> dict[str, Any]:
    progress_lock = threading.Lock()
    progress: dict[str, Any] = {
        "phase": "syncing_data", "current": 0, "total": 0, "percent": 0.0,
        "detail": "准备同步数据",
    }

    def progress_cb(msg: dict[str, Any]) -> None:
        with progress_lock:
            progress.update(msg)

    stop_hb = threading.Event()

    def heartbeat_loop() -> None:
        while True:
            with progress_lock:
                snapshot = dict(progress)
            try:
                _post_heartbeat(client, data_dir, activity="syncing_data", activity_progress=snapshot)
            except Exception as exc:  # noqa: BLE001
                logger.warning("worker sync heartbeat failed: %s", exc)
            if stop_hb.wait(HEARTBEAT_SECONDS):
                return

    hb_thread = threading.Thread(target=heartbeat_loop, name="worker-sync-heartbeat", daemon=True)
    hb_thread.start()
    try:
        return sync_worker_data(
            cloud_url=cloud_url, token=token, data_dir=data_dir,
            manifest=manifest, sharecode=sharecode, progress_cb=progress_cb,
            verify_local=verify_local,
        )
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2.0)


def _sync_definitions_with_heartbeat(
    client: WorkerCloudClient, data_dir: Path, *,
    cloud_url: str, token: str, sharecode: str,
) -> dict[str, Any]:
    progress_lock = threading.Lock()
    progress: dict[str, Any] = {
        "phase": "syncing_definitions", "current": 0, "total": 0,
        "percent": 0.0, "detail": "同步策略定义",
    }
    started = threading.Event()
    stop_hb = threading.Event()

    def progress_cb(msg: dict[str, Any]) -> None:
        with progress_lock:
            for key in ("phase", "current", "total", "percent", "detail"):
                if key in msg:
                    progress[key] = msg[key]
            progress["phase"] = "syncing_definitions"
            snapshot = dict(progress)
            first = not started.is_set()
        if first:
            started.set()
            _set_status(
                data_dir, state="syncing", activity="syncing_definitions",
                activity_progress=snapshot,
            )

    def heartbeat_loop() -> None:
        while not started.is_set():
            if stop_hb.wait(0.05):
                return
        while not stop_hb.wait(HEARTBEAT_SECONDS):
            with progress_lock:
                snapshot = dict(progress)
            try:
                _post_heartbeat(
                    client, data_dir, activity="syncing_definitions",
                    activity_progress=snapshot,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("worker definitions heartbeat failed: %s", exc)

    hb_thread = threading.Thread(
        target=heartbeat_loop, name="worker-definitions-heartbeat", daemon=True,
    )
    hb_thread.start()
    try:
        return sync_worker_definitions(
            cloud_url=cloud_url, token=token, data_dir=data_dir, sharecode=sharecode,
            progress_cb=progress_cb,
        )
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2.0)


def _register_if_needed(client: WorkerCloudClient, data_dir: Path, cloud_url: str, sharecode: str = "") -> None:
    node = get_local_node(data_dir)
    try:
        stored_url, stored_code = normalize_cloud_target(
            node.get("cloud_url"), node.get("sharecode"),
        )
    except ValueError:
        stored_url, stored_code = "", ""
    if (
        node.get("node_id") and node.get("has_token")
        and stored_url == cloud_url
        and stored_code == (sharecode or "")
    ):
        # Legacy node.json stored the raw share link (cloud_url with ?sharecode=
        # and an empty sharecode field).  Rewrite it to the normalized split so
        # future upgrades/restarts keep the same identity instead of registering
        # a duplicate node.
        if (
            (node.get("cloud_url") or "") != cloud_url
            or (node.get("sharecode") or "") != (sharecode or "")
        ):
            token = _read_json(_credentials_path(data_dir)).get("token")
            if token:
                _save_node_identity(
                    data_dir, node_id=node["node_id"],
                    name=node.get("name") or socket.gethostname() or "worker",
                    cloud_url=cloud_url, token=token, sharecode=sharecode,
                )
        return
    name = socket.gethostname() or platform.node() or "worker"
    data = client.post("/api/workers/register", {
        "name": name,
        "app_version": __version__,
        "protocol_version": WORKER_PROTOCOL_VERSION,
        "platform": f"{platform.system()} {platform.release()}",
        "machine_id": get_machine_id(data_dir),
    })
    node_id = data.get("node_id")
    token = data.get("token")
    if not node_id or not token:
        raise RuntimeError("云端注册未返回节点身份")
    _save_node_identity(data_dir, node_id=node_id, name=name, cloud_url=cloud_url, token=token, sharecode=sharecode)
    client.token = token
    _set_status(data_dir, registered=True, node_id=node_id)


def _worker_result_path(data_dir: Path | str, job_id: str) -> Path:
    return Path(data_dir) / "backtest_jobs" / "results" / f"{job_id}.json.gz"


def _worker_job_meta_path(data_dir: Path | str, job_id: str) -> Path:
    return Path(data_dir) / "backtest_jobs" / "results" / f"{job_id}.job.json"


def save_local_worker_result(
    data_dir: Path | str, job_id: str, result: Any, *, job: dict[str, Any] | None = None,
) -> Path:
    """Persist a worker-executed result snapshot locally for offline result replay."""
    path = _worker_result_path(data_dir, job_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(result, ensure_ascii=False, default=str).encode("utf-8")
    tmp = path.with_name(f".{path.name}.tmp")
    with gzip.open(tmp, "wb") as fh:
        fh.write(payload)
    tmp.replace(path)
    config = (job or {}).get("config") or {}
    task = (job or {}).get("task") or {}
    strategy_id = config.get("strategy_id") or task.get("strategy_id")
    metrics: dict[str, Any] = {}
    try:
        from app.api.backtest_jobs import _extract_metrics

        metrics = _extract_metrics(result if isinstance(result, dict) else {})
    except Exception:  # noqa: BLE001 — 详情摘要在本地结果回放中仅作辅助
        logger.debug("extract local worker result metrics failed", exc_info=True)
    meta = {
        "job_id": job_id,
        "kind": (job or {}).get("kind") or "strategy",
        "status": "succeeded",
        "name": strategy_id,
        "strategy_id": strategy_id,
        "start": config.get("start"),
        "end": config.get("end"),
        "mode": config.get("mode"),
        "objective": config.get("objective"),
        "created_at": (job or {}).get("created_at"),
        "started_at": (job or {}).get("started_at"),
        "finished_at": datetime.now(UTC).isoformat(),
        "duration_ms": None,
        "error": None,
        "metrics": metrics,
        "progress_count": 0,
        "has_result": True,
        "research": False,
        "formal_assessment": False,
        "progress": [],
        "local_snapshot": True,
    }
    atomic_write_text(
        _worker_job_meta_path(data_dir, job_id),
        json.dumps(meta, ensure_ascii=False, default=str),
    )
    return path


def has_local_worker_result(data_dir: Path | str, job_id: str) -> bool:
    return _worker_result_path(data_dir, job_id).is_file()


def local_worker_result_bytes(data_dir: Path | str, job_id: str) -> bytes | None:
    path = _worker_result_path(data_dir, job_id)
    if not path.is_file():
        return None
    try:
        with gzip.open(path, "rb") as fh:
            return fh.read()
    except (OSError, EOFError):
        logger.warning("读取本机 worker 结果失败: %s", path, exc_info=True)
        return None


def local_worker_job_detail(data_dir: Path | str, job_id: str) -> dict[str, Any] | None:
    if not has_local_worker_result(data_dir, job_id):
        return None
    meta_path = _worker_job_meta_path(data_dir, job_id)
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        meta = {}
    if not isinstance(meta, dict) or not meta:
        meta = {
            "job_id": job_id,
            "kind": "strategy",
            "status": "succeeded",
            "name": None,
            "strategy_id": None,
            "start": None,
            "end": None,
            "created_at": None,
            "started_at": None,
            "finished_at": None,
            "duration_ms": None,
            "error": None,
            "metrics": {},
            "progress_count": 0,
            "has_result": True,
            "research": False,
            "formal_assessment": False,
            "progress": [],
        }
    meta["job_id"] = job_id
    meta["status"] = "succeeded"
    meta["has_result"] = True
    meta.setdefault("progress", [])
    return meta


def _prepare_remote_task(job: dict[str, Any], data_dir: Path) -> dict[str, Any]:
    task = dict(job.get("task") or {})
    if not task:
        raise ValueError("云端未返回任务执行包")
    task["data_dir"] = str(Path(data_dir).resolve())
    if task.get("kind") == "agent_research":
        task["deadline"] = time.monotonic() + float(task.get("timeout_seconds") or 120)
    if task.get("kind") in ("signal_assessment", "signal_scan"):
        detail_dir = Path(data_dir) / "backtest_jobs" / "results"
        detail_dir.mkdir(parents=True, exist_ok=True)
        task["signal_detail_path"] = str(detail_dir / f"{job['id']}.signal-events.parquet")
    return task


def _upload_signal_detail(client: WorkerCloudClient, job_id: str, path: Path) -> None:
    with path.open("rb") as fh:
        resp = client.http.post(
            client.url(f"/api/workers/tasks/{job_id}/signal-detail"),
            content=fh,
            headers={**client.headers(), "Content-Type": "application/octet-stream"},
            timeout=httpx_timeout(),
        )
    resp.raise_for_status()


def _run_claimed_job(
    client: WorkerCloudClient, data_dir: Path, job: dict[str, Any], token: str,
) -> None:
    from app.backtest.worker import run_worker_task

    job_id = str(job["id"])
    cancel_event = threading.Event()
    progress_lock = threading.Lock()
    pending_progress: list[dict[str, Any]] = []
    stop_hb = threading.Event()
    cancel_seen = {"value": False}

    activity_progress: dict[str, Any] = {
        "phase": "starting", "current": 0, "total": 0, "percent": 0.0, "detail": "回测执行中",
    }

    def progress_cb(msg: dict[str, Any]) -> None:
        with progress_lock:
            pending_progress.append(msg)

    def heartbeat_loop() -> None:
        nonlocal activity_progress
        while True:
            with progress_lock:
                chunk = list(pending_progress)
                pending_progress.clear()
                if chunk:
                    activity_progress = _summarize_progress(chunk[-1])
            try:
                resp = _post_heartbeat(
                    client, data_dir, activity="running_job",
                    activity_progress=activity_progress,
                    running_job_id=job_id, progress=chunk,
                )
            except Exception as exc:  # noqa: BLE001
                logger.warning("worker task heartbeat failed: %s", exc)
                if stop_hb.wait(HEARTBEAT_SECONDS):
                    return
                continue
            if chunk:
                with _STATUS_LOCK:
                    _STATUS["last_progress"] = chunk[-1]
            if resp.get("cancel"):
                cancel_seen["value"] = True
                cancel_event.set()
                return
            if resp.get("task_valid") is False:
                cancel_seen["value"] = True
                cancel_event.set()
                return
            if stop_hb.wait(HEARTBEAT_SECONDS):
                return

    _set_status(
        data_dir, current_job_id=job_id, current_job_state="running", last_error=None,
        activity="running_job", activity_progress=activity_progress,
    )
    hb_thread = threading.Thread(target=heartbeat_loop, name="worker-task-heartbeat", daemon=True)
    hb_thread.start()
    try:
        task = _prepare_remote_task(job, data_dir)
        result = run_worker_task(task, progress_cb, cancel_event)
        with progress_lock:
            chunk = list(pending_progress)
            pending_progress.clear()
        error = result.get("error") if isinstance(result, dict) else getattr(result, "error", None)
        executed_revision = local_data_revision(data_dir)
        if cancel_seen["value"] or cancel_event.is_set():
            _set_status(data_dir, current_job_id=None, current_job_state="cancelled")
            return
        if error:
            _upload_failure(client, job_id, str(error), executed_revision)
            _set_status(data_dir, current_job_id=None, current_job_state="failed", last_error=str(error))
            return
        detail_path = Path(task["signal_detail_path"]) if task.get("signal_detail_path") else None
        if detail_path is not None and detail_path.is_file():
            _upload_signal_detail(client, job_id, detail_path)
        try:
            save_local_worker_result(data_dir, job_id, result, job=job)
        except Exception:  # noqa: BLE001 — 本机快照失败不阻断云端回传
            logger.warning("保存本机 worker 结果快照失败: %s", job_id, exc_info=True)
        payload = json.dumps(result, ensure_ascii=False, default=str).encode("utf-8")
        body = gzip.compress(payload)
        resp = client.http.post(
            client.url(f"/api/workers/tasks/{job_id}/result?success=true{_revision_query(executed_revision)}"),
            content=body,
            headers={**client.headers(), "Content-Type": "application/gzip"},
            timeout=httpx_timeout(),
        )
        resp.raise_for_status()
        _set_status(data_dir, current_job_id=None, current_job_state="succeeded", last_progress=chunk[-1] if chunk else None)
    except Exception as exc:
        logger.exception("remote worker job %s failed", job_id)
        try:
            _upload_failure(client, job_id, str(exc), local_data_revision(data_dir))
        except Exception:
            logger.exception("upload failure for %s failed", job_id)
        _set_status(data_dir, current_job_id=None, current_job_state="failed", last_error=str(exc))
    finally:
        stop_hb.set()
        hb_thread.join(timeout=2.0)
        _set_status(data_dir, activity="idle", activity_progress={})


def httpx_timeout():
    import httpx

    return httpx.Timeout(300.0, connect=15.0)


def _revision_query(data_revision: str | None) -> str:
    return f"&data_revision={quote(data_revision, safe='')}" if data_revision else ""


def _upload_failure(client: WorkerCloudClient, job_id: str, error: str, data_revision: str | None = None) -> None:
    resp = client.http.post(
        client.url(f"/api/workers/tasks/{job_id}/result?success=false{_revision_query(data_revision)}"),
        json={"error": error},
        headers={**client.headers(), "Content-Type": "application/json"},
        timeout=httpx_timeout(),
    )
    resp.raise_for_status()


def _report_reupload_failure(client: WorkerCloudClient, job_id: str, error: str) -> None:
    try:
        client.post(f"/api/workers/tasks/{job_id}/reupload-status", {"ok": False, "error": error[:500]})
    except Exception:  # noqa: BLE001 — 回报失败不阻断 worker 主循环
        logger.warning("report reupload status failed for %s", job_id, exc_info=True)


def _reupload_local_result(client: WorkerCloudClient, data_dir: Path, job_id: str) -> bool:
    """把本机保存的结果快照重新上传到云端（人工在任务池点击「重新上传结果」后触发）。"""
    payload = local_worker_result_bytes(data_dir, job_id)
    if payload is None:
        logger.warning("reupload skipped for %s: 本机没有结果快照", job_id)
        _report_reupload_failure(client, job_id, "本机没有该任务的结果快照")
        return False
    body = gzip.compress(payload)
    try:
        resp = client.http.post(
            client.url(f"/api/workers/tasks/{job_id}/result?success=true{_revision_query(local_data_revision(data_dir))}"),
            content=body,
            headers={**client.headers(), "Content-Type": "application/gzip"},
            timeout=httpx_timeout(),
        )
    except Exception as exc:  # noqa: BLE001 — 网络/服务暂时不可用，保留请求下一轮心跳重试
        logger.warning("reupload result %s failed, will retry: %s", job_id, exc)
        return False
    if resp.status_code >= 500:
        logger.warning("reupload result %s got HTTP %s, will retry", job_id, resp.status_code)
        return False
    if resp.status_code >= 400:
        detail = (resp.text or "")[:200]
        logger.warning("reupload result %s rejected: HTTP %s %s", job_id, resp.status_code, detail)
        _report_reupload_failure(client, job_id, f"云端拒绝重新上传（HTTP {resp.status_code}）")
        return False
    logger.info("reupload result %s succeeded", job_id)
    return True


def _handle_reupload_requests(client: WorkerCloudClient, data_dir: Path, job_ids: Any) -> None:
    if not isinstance(job_ids, list):
        return
    for job_id in job_ids:
        if _STOP.is_set():
            return
        if isinstance(job_id, str) and job_id:
            _reupload_local_result(client, data_dir, job_id)


def _worker_loop(data_dir: Path) -> None:
    cfg = get_runtime_config(data_dir)
    cloud_url = cfg["cloud_url"]
    sharecode = cfg.get("sharecode") or ""
    if not cloud_url:
        _set_status(data_dir, connected=False, state="waiting_config", last_error="未配置云端地址")
        return
    node = get_local_node(data_dir)
    token = _read_json(_credentials_path(data_dir)).get("token")
    client = WorkerCloudClient(cloud_url, token, sharecode)
    last_idle_sync = 0.0
    last_local_audit = time.time()
    _cleanup_sync_temps(data_dir)
    _set_status(
        data_dir, current_job_id=None, current_job_state=None, state="starting", last_error=None,
        activity="idle", activity_progress={},
    )
    try:
        while not _STOP.is_set():
            try:
                _register_if_needed(client, data_dir, cloud_url, sharecode)
                node = get_local_node(data_dir)
                token = _read_json(_credentials_path(data_dir)).get("token")
                client.token = token
                if node.get("cloud_url") and (
                    node.get("cloud_url") != cloud_url or (node.get("sharecode") or "") != sharecode
                ):
                    # cloud address or share code changed; restart is the normal switch path
                    _set_status(data_dir, connected=False, state="waiting_restart", last_error="云端地址或分享码已变化，请重启")
                    _STOP.wait(POLL_SECONDS)
                    continue
                hb = _post_heartbeat(client, data_dir, activity="idle", activity_progress={})
                status = hb.get("status")
                if status != "enabled":
                    _set_status(data_dir, connected=True, state=status or "pending", last_error=None)
                    _STOP.wait(POLL_SECONDS)
                    continue
                if hb.get("protocol_ok") is False:
                    _set_status(data_dir, connected=True, state="version_mismatch", last_error="需要升级 worker 程序")
                    _STOP.wait(POLL_SECONDS)
                    continue
                _set_status(data_dir, connected=True, state="idle", last_error=None)
                reupload_jobs = hb.get("reupload_jobs")
                if isinstance(reupload_jobs, list) and reupload_jobs:
                    _set_status(
                        data_dir, activity="reuploading_result",
                        activity_progress={"phase": "reupload_result", "detail": "重新上传结果"},
                    )
                    _handle_reupload_requests(client, data_dir, reupload_jobs)
                    _set_status(data_dir, state="idle", activity="idle", activity_progress={})
                now = time.time()
                local_rev = local_data_revision(data_dir)
                cloud_rev = str(hb.get("current_manifest_revision") or "")
                stale = bool(cloud_rev and cloud_rev != local_rev)
                idle_sync_due = stale and (now - last_idle_sync >= DATA_MANIFEST_CHECK_SECONDS)
                audit_due = now - last_local_audit >= DATA_LOCAL_AUDIT_SECONDS
                if local_rev is None or idle_sync_due or audit_due:
                    manifest_resp = client.get("/api/workers/data/manifest")
                    manifest_rev = str(manifest_resp.get("revision") or "")
                    manifest_changed = bool(manifest_rev and manifest_rev != local_rev)
                    if local_rev is None or manifest_changed:
                        _set_status(
                            data_dir, state="syncing", activity="syncing_data",
                            activity_progress={
                                "phase": "syncing_data", "current": 0, "total": 0,
                                "percent": 0.0, "detail": "准备同步数据",
                            },
                        )
                        try:
                            _sync_with_heartbeat(
                                client, data_dir, cloud_url=cloud_url, token=token,
                                sharecode=sharecode, manifest=manifest_resp,
                                verify_local=audit_due,
                            )
                            last_idle_sync = time.time()
                            if audit_due:
                                last_local_audit = time.time()
                            _set_status(data_dir, activity="idle", activity_progress={})
                        except Exception as exc:  # noqa: BLE001
                            _set_status(
                                data_dir, state="sync_failed", last_error=str(exc),
                                activity="error", activity_progress={"phase": "error", "detail": str(exc)[:300]},
                            )
                            _STOP.wait(POLL_SECONDS)
                            continue
                    else:
                        last_idle_sync = time.time()
                        if audit_due:
                            # 云端 revision 未变，仅做本地完整性审计；无缺失时保持 idle 不闪烁。
                            try:
                                sync_worker_data(
                                    cloud_url=cloud_url, token=token, data_dir=data_dir,
                                    manifest=manifest_resp, sharecode=sharecode,
                                    verify_local=True,
                                )
                                last_local_audit = time.time()
                            except Exception as exc:  # noqa: BLE001
                                logger.warning("worker local data audit failed: %s", exc)
                if _STOP.is_set():
                    break
                # 任务依赖本机策略/信号/因子定义: 每次领取前先查 manifest；
                # 仅 revision/本机文件确实变化时才进入 syncing_definitions 状态。
                try:
                    _sync_definitions_with_heartbeat(
                        client, data_dir, cloud_url=cloud_url, token=token, sharecode=sharecode,
                    )
                    _set_status(data_dir, state="idle", activity="idle", activity_progress={})
                except Exception as exc:  # noqa: BLE001
                    _set_status(
                        data_dir, state="sync_failed",
                        last_error=f"策略定义同步失败: {exc}",
                        activity="error",
                        activity_progress={"phase": "error", "detail": f"策略定义同步失败: {exc}"[:300]},
                    )
                    _STOP.wait(POLL_SECONDS)
                    continue
                job = client.post(
                    "/api/workers/tasks/claim",
                    {"data_revision": local_data_revision(data_dir) or ""},
                )
                if job and job.get("needs_sync"):
                    # 有任务待领取但本地数据版本落后：先同步到云端当前版本再重试领取，
                    # 空闲时不会因为云端 revision 变化而反复进入 syncing_data。
                    manifest_resp = client.get("/api/workers/data/manifest")
                    _set_status(
                        data_dir, state="syncing", activity="syncing_data",
                        activity_progress={
                            "phase": "syncing_data", "current": 0, "total": 0,
                            "percent": 0.0, "detail": "准备同步数据",
                        },
                    )
                    try:
                        _sync_with_heartbeat(
                            client, data_dir, cloud_url=cloud_url, token=token,
                            sharecode=sharecode, manifest=manifest_resp,
                            verify_local=True,
                        )
                        last_idle_sync = time.time()
                        last_local_audit = time.time()
                        _set_status(data_dir, activity="idle", activity_progress={})
                    except Exception as exc:  # noqa: BLE001
                        _set_status(
                            data_dir, state="sync_failed", last_error=str(exc),
                            activity="error", activity_progress={"phase": "error", "detail": str(exc)[:300]},
                        )
                        _STOP.wait(POLL_SECONDS)
                    continue
                if job and job.get("id"):
                    _run_claimed_job(client, data_dir, job, token)
                else:
                    _STOP.wait(POLL_SECONDS)
            except Exception as exc:  # noqa: BLE001
                logger.warning("worker loop error: %s", exc)
                # token 被重置时清除本地身份，下一轮重新注册等待管理员通过。
                status_code = getattr(getattr(exc, "response", None), "status_code", None)
                if status_code == 401:
                    _credentials_path(data_dir).unlink(missing_ok=True)
                    _node_path(data_dir).unlink(missing_ok=True)
                _set_status(
                    data_dir, connected=False, state="error", last_error=str(exc),
                    activity="error", activity_progress={"phase": "error", "detail": str(exc)[:300]},
                )
                _STOP.wait(POLL_SECONDS)
    finally:
        client.close()


def _cleanup_sync_temps(data_dir: Path) -> None:
    """Remove interrupted sync staging files inside managed table roots only."""
    from app.services.worker_data_sync import SYNC_TABLE_ROOTS

    for table in SYNC_TABLE_ROOTS:
        base = data_dir / table
        if not base.is_dir():
            continue
        for tmp in base.rglob("*.worker-tmp"):
            try:
                if tmp.is_file():
                    tmp.unlink()
            except OSError:
                logger.debug("cleanup worker temp failed: %s", tmp, exc_info=True)


def start_worker_background(data_dir: Path | str | None = None) -> bool:
    global _THREAD
    root = Path(data_dir or settings.data_dir).resolve()
    if _THREAD is not None and _THREAD.is_alive():
        return True
    _STOP.clear()
    _THREAD = threading.Thread(target=_worker_loop, args=(root,), name="remote-worker", daemon=True)
    _THREAD.start()
    return True


def stop_worker_background() -> None:
    global _THREAD
    _STOP.set()
    ev = _INFLIGHT_CANCEL
    if ev is not None:
        ev.set()
    if _THREAD is not None and _THREAD.is_alive():
        _THREAD.join(timeout=5.0)
    _THREAD = None
