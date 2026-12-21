"""行情数据备份 / 恢复 API。

导出与恢复都是重 IO 任务，走后台线程 + 进度轮询；打包/写盘期间占住重任务
执行槽并暂停实时行情与分钟增量，避免"边写边打包"产生半截分区。

上传只落临时文件，检查阶段不写正式目录；应用阶段才替换分区，且默认整分区
覆盖（快），可选按主键合并（保留本地独占行）。
"""
from __future__ import annotations

import logging
import shutil
import threading
import time
import uuid
from contextlib import contextmanager, suppress
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from app.api.auth import require_management
from app.services import data_backup
from app.services.data_backup import BackupCancelled, BackupError

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/data-backup", tags=["data-backup"],
                   dependencies=[Depends(require_management)])

_TASKS: dict[str, dict] = {}
_TASKS_LOCK = threading.Lock()


class ExportIn(BaseModel):
    tables: list[str] | None = None


class UploadRef(BaseModel):
    upload_id: str = Field(min_length=8, max_length=64)


class ApplyIn(UploadRef):
    tables: list[str] | None = None
    mode: Literal["replace", "merge"] = "replace"


def _data_dir(request: Request) -> Path:
    return request.app.state.repo.store.data_dir


def _upload_path(data_dir: Path, upload_id: str) -> Path:
    if not upload_id.isalnum():
        raise HTTPException(400, "上传标识不合法")
    return data_backup.work_root(data_dir) / "uploads" / upload_id / "upload.zip"


def _task_new(kind: str) -> dict:
    task = {"id": uuid.uuid4().hex, "kind": kind, "state": "queued", "phase": "queued",
            "done": 0, "total": 0, "bytes": 0, "error": "", "result": None,
            "created_at": time.time(), "file": "", "filename": "", "cancel": False}
    with _TASKS_LOCK:
        _TASKS[task["id"]] = task
        # 只留最近 40 条终态任务，避免长时间运行后字典无限增长。
        if len(_TASKS) > 40:
            finished = sorted((t for t in _TASKS.values() if t["state"] in
                               ("succeeded", "failed", "cancelled")), key=lambda t: t["created_at"])
            for stale in finished[:len(_TASKS) - 40]:
                _TASKS.pop(stale["id"], None)
    return task


def _task_drop(task_id: str) -> None:
    with _TASKS_LOCK:
        _TASKS.pop(task_id, None)


def _task_view(task: dict) -> dict:
    return {key: task[key] for key in
            ("id", "kind", "state", "phase", "done", "total", "bytes", "error", "result", "created_at")}


def _sweep(data_dir: Path) -> None:
    """开工前扫一遍：24 小时前的目录，以及重启后没人认领的包，都占着磁盘。"""
    data_backup.cleanup_stale(data_dir)
    with _TASKS_LOCK:
        alive = {task["id"] for task in _TASKS.values()}
    data_backup.sweep_orphans(data_dir, alive)


def _progress(task: dict):
    def report(phase: str, done: int, total: int, size: int) -> None:
        task.update(state="running", phase=phase, done=done, total=total, bytes=size)
    return report


@contextmanager
def _market_paused(app):
    """导出/恢复期间暂停实时行情与分钟增量，避免分区被并发改写。"""
    quotes = getattr(app.state, "quote_service", None)
    minute = getattr(app.state, "minute_refresh", None)
    minute_running = False
    if minute is not None:
        with suppress(Exception):
            minute_running = bool(minute.status().get("running"))
            minute.stop()
    try:
        if quotes is not None:
            with quotes.paused():
                yield
        else:
            yield
    finally:
        if minute is not None and minute_running:
            with suppress(Exception):
                minute.start()


# ── 估算 ──────────────────────────────────────────────────


@router.get("/estimate")
def get_estimate(request: Request, tables: str = "") -> dict:
    keys = [key for key in tables.split(",") if key] or None
    return data_backup.estimate(_data_dir(request), keys)


# ── 导出 ──────────────────────────────────────────────────


@router.post("/export")
def start_export(request: Request, body: ExportIn) -> dict:
    data_dir = _data_dir(request)
    _sweep(data_dir)
    task = _task_new("export")
    from app.services.pipeline_jobs import release_run_slot, try_acquire_run_slot

    if not try_acquire_run_slot(task["id"]):
        _task_drop(task["id"])
        raise HTTPException(409, "有数据任务在运行（同步 / 修复 / 重算 / 清空），请稍后再试")

    threading.Thread(target=_export_worker, args=(request.app, task, body.tables), daemon=True).start()
    return {"task_id": task["id"]}


def _export_worker(app, task: dict, keys: list[str] | None) -> None:
    from app.services.pipeline_jobs import release_run_slot

    data_dir = app.state.repo.store.data_dir
    out = data_backup.work_root(data_dir) / task["id"] / "export.zip"
    try:
        task.update(state="running", phase="scanning")
        with _market_paused(app):
            manifest = data_backup.build_archive(
                data_dir, keys, out, progress=_progress(task),
                should_cancel=lambda: bool(task["cancel"]))
        task.update(state="succeeded", phase="done", file=str(out),
                    filename=data_backup.archive_filename(), result=manifest,
                    bytes=out.stat().st_size if out.exists() else task["bytes"])
    except BackupCancelled:
        task.update(state="cancelled", phase="done", error="任务已取消")
        shutil.rmtree(out.parent, ignore_errors=True)
    except BackupError as exc:
        task.update(state="failed", phase="done", error=str(exc))
        shutil.rmtree(out.parent, ignore_errors=True)
    except Exception as exc:  # noqa: BLE001 - 线程内异常只能写进任务状态
        logger.exception("行情数据导出失败")
        task.update(state="failed", phase="done", error=f"导出失败：{exc}")
        shutil.rmtree(out.parent, ignore_errors=True)
    finally:
        release_run_slot(task["id"])


# ── 任务 ──────────────────────────────────────────────────


@router.get("/tasks")
def list_tasks(kind: str = "", limit: int = 10) -> dict:
    """最近的备份 / 恢复任务。弹窗关掉后重开靠它接上仍在跑或已完成的那个。"""
    with _TASKS_LOCK:
        items = [task for task in _TASKS.values() if not kind or task["kind"] == kind]
    items.sort(key=lambda task: task["created_at"], reverse=True)
    return {"tasks": [_task_view(task) for task in items[:max(1, min(limit, 50))]]}


@router.get("/tasks/{task_id}")
def get_task(task_id: str) -> dict:
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
    if task is None:
        raise HTTPException(404, "任务不存在或已清理")
    return _task_view(task)


@router.get("/tasks/{task_id}/download")
def download_task(task_id: str):
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
    if task is None:
        raise HTTPException(404, "任务不存在或已清理")
    path = Path(task.get("file") or "")
    if task["kind"] != "export" or task["state"] != "succeeded":
        raise HTTPException(409, "备份尚未完成")
    if not path.is_file():
        raise HTTPException(404, "备份文件已过期清理，请重新打包")
    return FileResponse(path, media_type="application/zip", filename=task.get("filename") or path.name)


@router.delete("/tasks/{task_id}")
def cancel_task(task_id: str) -> dict:
    with _TASKS_LOCK:
        task = _TASKS.get(task_id)
    if task is None:
        return {"ok": True}
    if task["state"] in ("queued", "running"):
        task["cancel"] = True
        return {"ok": True, "cancelling": True}
    path = Path(task.get("file") or "")
    if path.is_file():
        shutil.rmtree(path.parent, ignore_errors=True)
    _task_drop(task_id)
    return {"ok": True}


# ── 上传 / 检查 / 应用 ───────────────────────────────────


@router.post("/upload")
async def upload_archive(request: Request, file: UploadFile = File(...)) -> dict:
    data_dir = _data_dir(request)
    upload_id = uuid.uuid4().hex
    target = _upload_path(data_dir, upload_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    received = 0
    try:
        with open(target, "wb") as sink:
            while chunk := await file.read(1 << 20):
                received += len(chunk)
                if received > data_backup.MAX_UPLOAD_BYTES:
                    raise HTTPException(413, "备份包超过 4GB 上限")
                sink.write(chunk)
    except BaseException:
        shutil.rmtree(target.parent, ignore_errors=True)
        raise
    finally:
        await file.close()
    if received == 0:
        shutil.rmtree(target.parent, ignore_errors=True)
        raise HTTPException(400, "上传的是空文件")
    return {"upload_id": upload_id, "bytes": received, "filename": file.filename or ""}


@router.post("/inspect")
def inspect_upload(request: Request, body: UploadRef) -> dict:
    data_dir = _data_dir(request)
    path = _upload_path(data_dir, body.upload_id)
    if not path.is_file():
        raise HTTPException(404, "上传文件不存在或已过期，请重新上传")
    try:
        return data_backup.inspect_archive(data_dir, path)
    except BackupError as exc:
        raise HTTPException(400, str(exc)) from exc


@router.post("/apply")
def apply_upload(request: Request, body: ApplyIn) -> dict:
    data_dir = _data_dir(request)
    path = _upload_path(data_dir, body.upload_id)
    if not path.is_file():
        raise HTTPException(404, "上传文件不存在或已过期，请重新上传")
    _sweep(data_dir)
    task = _task_new("restore")
    from app.services.pipeline_jobs import release_run_slot, try_acquire_run_slot

    if not try_acquire_run_slot(task["id"]):
        _task_drop(task["id"])
        raise HTTPException(409, "有数据任务在运行（同步 / 修复 / 重算 / 清空），请稍后再试")

    threading.Thread(target=_apply_worker,
                     args=(request.app, task, path, body.tables, body.mode), daemon=True).start()
    return {"task_id": task["id"]}


def _apply_worker(app, task: dict, archive_path: Path, keys: list[str] | None, mode: str) -> None:
    from app.services.pipeline_jobs import release_run_slot

    data_dir = app.state.repo.store.data_dir
    try:
        task.update(state="running", phase="restoring")
        with _market_paused(app):
            result = data_backup.apply_archive(
                data_dir, archive_path, keys, mode,
                work_dir=data_backup.work_root(data_dir) / task["id"],
                progress=_progress(task), should_cancel=lambda: bool(task["cancel"]))
        _refresh_after_restore(app, result)
        task.update(state="succeeded", phase="done", result=result)
    except BackupCancelled:
        task.update(state="cancelled", phase="done", error="任务已取消")
    except BackupError as exc:
        task.update(state="failed", phase="done", error=str(exc))
    except Exception as exc:  # noqa: BLE001
        logger.exception("行情数据恢复失败")
        task.update(state="failed", phase="done", error=f"恢复失败：{exc}")
    finally:
        release_run_slot(task["id"])
        shutil.rmtree(archive_path.parent, ignore_errors=True)
        if task["state"] == "succeeded":
            shutil.rmtree(data_backup.work_root(data_dir) / task["id"], ignore_errors=True)


def _refresh_after_restore(app, result: dict) -> None:
    """恢复后让内存缓存与 Enriched 代际跟上磁盘。"""
    data_dir = app.state.repo.store.data_dir
    tables = result.get("tables") or {}
    repo = getattr(app.state, "repo", None)
    if repo is not None:
        with suppress(Exception):
            repo.clear_cache()
        with suppress(Exception):
            repo.refresh_cache(background=True, warm_enriched=False)
    if "enriched" in tables:
        from app.enriched_generation import bump_enriched_generation

        with suppress(Exception):
            bump_enriched_generation(data_dir, "stock")
    if "daily" in tables:
        from app.services import strategy_cache

        with suppress(Exception):
            strategy_cache.clear_cache(data_dir)
    if "ext_data" in tables:
        # 扩展表 (概念/行业/自定义) 恢复后清掉所有维度消费方缓存
        with suppress(Exception):
            from app.services.ext_dimension import clear_dimension_cache

            clear_dimension_cache()
        with suppress(Exception):
            from app.services import rps_rotation

            rps_rotation.invalidate_dimension_cache()
            rps_rotation.invalidate_cache()
        with suppress(Exception):
            from app.api.overview import invalidate_overview_cache

            invalidate_overview_cache()
        with suppress(Exception):
            from app.factors import relative_strength

            relative_strength.clear_caches()
        svc = getattr(app.state, "sector_monitor_service", None)
        if svc is not None and hasattr(svc, "invalidate_catalog"):
            with suppress(Exception):
                svc.invalidate_catalog()
    from app.api.data import invalidate_storage_cache

    with suppress(Exception):
        invalidate_storage_cache()
