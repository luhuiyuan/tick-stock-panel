"""配置备份 API — 导出下载 / 导入预览 / 导入应用。

薄层: 参数接收 → service (config_backup.py) → 按 reload_hints 刷新进程内
引擎与数据源状态。路径白名单、内容校验、原子写、脱敏均在 service 层。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from starlette.concurrency import run_in_threadpool

from app.api.auth import require_management
from app.data_providers.custom import loader as custom_loader
from app.services import config_backup

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/config-backup",
    tags=["config-backup"],
    dependencies=[Depends(require_management)],
)

# B008: FastAPI 要求参数默认值为 File(...) 调用, 提为模块级单例复用。
_UPLOAD_FILE = File(...)


def _category_param(raw: str) -> frozenset[str] | None:
    """categories 逗号串 → 类别集合。空 = 不传 = 全量; 非法键由 service 丢弃。"""
    raw = (raw or "").strip()
    if not raw:
        return None
    return frozenset(k.strip() for k in raw.split(",") if k.strip())


@router.get("/export")
def export_backup(categories: str = "") -> Response:
    """导出用户配置为 ZIP 下载。categories 逗号分隔类别键, 不传导出全部 (不含密钥);
    显式包含 "secrets" 才打包明文密钥。"""
    try:
        data, filename = config_backup.build_backup(categories=_category_param(categories))
    except config_backup.ConfigBackupError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return Response(
        content=data,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


async def _read_upload(file: UploadFile) -> bytes:
    data = await file.read(config_backup.MAX_ARCHIVE_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="空文件")
    if len(data) > config_backup.MAX_ARCHIVE_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"备份文件超过 {config_backup.MAX_ARCHIVE_BYTES // 1024 // 1024}MB 上限",
        )
    return data


@router.post("/inspect")
async def inspect_backup(file: UploadFile = _UPLOAD_FILE) -> dict:
    """解析备份给出预览 (类别/数量/冲突), 不写任何文件。"""
    data = await _read_upload(file)
    try:
        return await run_in_threadpool(config_backup.inspect_archive, data)
    except config_backup.ConfigBackupError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.post("/apply")
async def apply_backup(
    request: Request,
    file: UploadFile = _UPLOAD_FILE,
    allow_overwrite: bool = Form(False),
    categories: str = Form(""),
) -> dict:
    data = await _read_upload(file)
    return await run_in_threadpool(_apply_backup, request, data, allow_overwrite, categories)


def _apply_backup(request: Request, data: bytes, allow_overwrite: bool, categories: str) -> dict:
    try:
        result = config_backup.apply_archive(
            data,
            allow_overwrite=allow_overwrite,
            categories=_category_param(categories),
        )
    except config_backup.ConfigBackupError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    imported_categories = {
        str(cat["key"])
        for cat in result.get("categories") or ()
        if isinstance(cat, dict) and cat.get("imported", 0) > 0
    }
    reload_backup_states(
        request,
        result.get("reload_hints") or {},
        imported_categories=imported_categories,
        preferences_merged=bool(result.get("preferences_merged")),
    )
    return result


def reload_backup_states(
    request: Request,
    hints: dict,
    *,
    imported_categories: set[str] | None = None,
    preferences_merged: bool = False,
) -> None:
    """按导入结果刷新进程内状态 (因子/扩展表 → 信号/缓存 → 策略引擎 → 监控/数据源)。"""
    cats = imported_categories or set()
    state = request.app.state
    repo = getattr(state, "repo", None)
    store = getattr(repo, "store", None) if repo is not None else None
    data_dir = getattr(store, "data_dir", None)
    if data_dir is None:
        from app.config import settings

        data_dir = settings.data_dir

    ext_changed = bool(hints.get("ext_data") or "ext_data" in cats)
    factors_or_ext_changed = bool(
        hints.get("custom_factors")
        or ext_changed
        or "custom_factors" in cats
        or "ext_data" in cats
    )
    if factors_or_ext_changed:
        from app.factors.store import reload_runtime_registry

        reload_runtime_registry(data_dir)
        if ext_changed:
            pull_scheduler = getattr(state, "pull_scheduler", None)
            if pull_scheduler is not None and hasattr(pull_scheduler, "refresh"):
                pull_scheduler.refresh(data_dir)

    needs_resource_refresh = bool(
        hints.get("custom_signals")
        or hints.get("strategies")
        or factors_or_ext_changed
        or "strategy_overrides" in cats
    )
    if needs_resource_refresh:
        from app.api.definitions import refresh_resource_state

        refresh_resource_state(request)

    if (
        hints.get("strategies")
        or hints.get("custom_signals")
        or factors_or_ext_changed
        or "strategy_overrides" in cats
    ):
        engine = getattr(state, "strategy_engine", None)
        if engine is not None:
            engine.reload()
    if hints.get("monitor_rules"):
        monitor_engine = getattr(state, "monitor_engine", None)
        if monitor_engine is not None and data_dir is not None:
            # 恢复旧备份后立即迁移板块监控 target key, 无需重启即可匹配新目录
            from app.services.sector_monitor import migrate_saved_rules

            rules, migrated = migrate_saved_rules(data_dir)
            if migrated:
                logger.info("sector monitor target keys migrated after restore: %d rules", migrated)
            monitor_engine.set_rules(rules)
    if hints.get("data_sources"):
        custom_loader.load_all()
    if ext_changed and data_dir is not None:
        # 恢复的扩展表配置可能新增/改动了调度 → 立即重建定时拉取任务
        try:
            from app.services.ext_pull import pull_scheduler

            pull_scheduler.refresh(data_dir)
        except Exception as exc:  # noqa: BLE001 — 刷新失败不阻断导入结果返回
            logger.warning("恢复扩展表配置后刷新拉取调度失败: %s", exc)
    if (ext_changed or preferences_merged) and repo is not None:
        # 扩展表配置或维度偏好 (ext_dimension_sources) 变化 → 清下游缓存
        try:
            from app.api.ext_data import _invalidate_dimension_consumers

            _invalidate_dimension_consumers(request)
        except Exception as exc:  # noqa: BLE001
            logger.warning("恢复后清理维度消费方缓存失败: %s", exc)
