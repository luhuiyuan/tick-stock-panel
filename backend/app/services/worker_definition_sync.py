"""远程 worker 策略定义自动同步 — 领取任务前从云端对齐策略/调参/信号/因子/仓位策略。

云端提供只含定义类配置的清单与配置备份归档 (复用 config_backup 的导出/校验),
worker 拉取归档后直接调用 apply_archive 落盘 (原子写 + AST 安全校验 + JSON 校验),
再删除云端已不存在的本机定义文件, 保证两端定义一致、策略定义指纹可比对。
"""
from __future__ import annotations

import hashlib
import json
import logging
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any

from app.config import settings
from app.services import config_backup
from app.services.fs_utils import atomic_write_text
from app.services.worker_data_sync import WorkerSyncError, build_worker_url

logger = logging.getLogger(__name__)

DEFINITION_CATEGORIES = config_backup.WORKER_DEFINITION_CATEGORIES

# fast-match 的全量本地校验按 TTL 缓存；目录 mtime/状态文件变化和 revision 变化会立即失效。
LOCAL_MATCH_TTL_SECONDS = 15.0
_MATCH_CACHE: dict[str, dict[str, Any]] = {}
_MATCH_CACHE_LOCK = threading.Lock()

_ALLOWED_DIRS: dict[tuple[str, str], str] = {
    ("strategies", "custom"): ".py",
    ("strategies", "ai"): ".py",
    ("strategies", "composite"): ".py",
    ("user_data", "strategy_overrides"): ".json",
    ("user_data", "custom_signals"): ".json",
    ("user_data", "custom_factors"): ".json",
    ("user_data", "position_policies"): ".py",
}


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_rel(rel: str) -> None:
    if not isinstance(rel, str) or not rel or "\\" in rel:
        raise WorkerSyncError("非法的策略定义同步路径")
    parts = PurePosixPath(rel).parts
    if len(parts) != 3 or parts[0] == ".." or parts[2].startswith("."):
        raise WorkerSyncError("非法的策略定义同步路径")
    suffix = _ALLOWED_DIRS.get((parts[0], parts[1]))
    if suffix is None or not parts[2].endswith(suffix):
        raise WorkerSyncError("非法的策略定义同步路径")


def _resolve_target(root: Path, rel: str) -> Path:
    _validate_rel(rel)
    base = root.resolve()
    target = (base / rel).resolve(strict=False)
    if not target.is_relative_to(base):
        raise WorkerSyncError("非法的策略定义同步路径")
    return target


def _local_size_matches(root: Path, rel: str, size: int) -> bool:
    """相对路径已由 _validate_rel 校验，直接基于已解析 root 拼路径后单次 stat。"""
    _validate_rel(rel)
    try:
        st = (root / rel).stat()
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and st.st_size == size


def build_definition_manifest(data_dir: Path | str | None = None) -> dict[str, Any]:
    """云端生成定义清单: 相对路径 + 大小 + sha256, revision 由清单内容决定。"""
    root = Path(data_dir or settings.data_dir).resolve()
    files: list[dict[str, Any]] = []
    for path in config_backup.definition_file_paths(root):
        rel = path.relative_to(root).as_posix()
        _validate_rel(rel)
        st = path.stat()
        files.append({"path": rel, "size": st.st_size, "sha256": _sha256_file(path)})
    files.sort(key=lambda item: item["path"])
    payload = "\n".join(f"{f['path']}\0{f['size']}\0{f['sha256']}" for f in files)
    revision = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return {"revision": revision, "files": files}


def _state_path(root: Path) -> Path:
    return root / "worker" / "definitions_state.json"


def _load_state(root: Path) -> dict[str, Any]:
    try:
        raw = json.loads(_state_path(root).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _manifest_entries(manifest: dict[str, Any]) -> list[tuple[str, int, str]]:
    raw = manifest.get("files")
    if not isinstance(raw, list):
        raise WorkerSyncError("策略定义清单缺少 files")
    entries: list[tuple[str, int, str]] = []
    for item in raw:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str):
            raise WorkerSyncError("策略定义清单条目无效")
        rel = item["path"]
        _validate_rel(rel)
        entries.append((rel, int(item.get("size") or 0), str(item.get("sha256") or "")))
    return entries


def _file_signature(path: Path) -> tuple[int, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size, st.st_ino)


def _definition_dirs_signature(root: Path) -> tuple[Any, ...]:
    """目录级变化（新增/删除文件）无需等 TTL，立即触发全量校验。"""
    return tuple(
        (top, sub, _file_signature(root / top / sub))
        for top, sub in sorted(_ALLOWED_DIRS)
    )


def invalidate_definition_match_cache(root: Path | str | None = None) -> None:
    """定义落盘后主动失效 fast-match 缓存；不传 root 时清空全部。"""
    with _MATCH_CACHE_LOCK:
        if root is None:
            _MATCH_CACHE.clear()
            return
        _MATCH_CACHE.pop(str(Path(root).resolve()), None)


def _manifest_matches_local(root: Path, revision: str, entries: list[tuple[str, int, str]]) -> bool:
    root = Path(root).resolve()
    cache_key = str(root)
    state_sig = _file_signature(_state_path(root))
    dirs_sig = _definition_dirs_signature(root)
    now = time.monotonic()
    with _MATCH_CACHE_LOCK:
        cached = _MATCH_CACHE.get(cache_key)
        if (
            cached is not None
            and cached["revision"] == revision
            and cached["state_sig"] == state_sig
            and cached["dirs_sig"] == dirs_sig
            and now - float(cached["checked_at"]) < LOCAL_MATCH_TTL_SECONDS
        ):
            return bool(cached["matched"])

    state = _load_state(root)
    state_files = state.get("files") if isinstance(state.get("files"), dict) else {}
    matched = (
        state.get("revision") == revision
        and len(state_files) == len(entries)
    )
    if matched:
        for rel, size, sha in entries:
            state_entry = state_files.get(rel)
            if (
                not isinstance(state_entry, dict)
                or state_entry.get("size") != size
                or state_entry.get("sha256") != sha
                or not _local_size_matches(root, rel, size)
            ):
                matched = False
                break
    with _MATCH_CACHE_LOCK:
        if len(_MATCH_CACHE) >= 32 and cache_key not in _MATCH_CACHE:
            _MATCH_CACHE.clear()
        _MATCH_CACHE[cache_key] = {
            "revision": revision,
            "state_sig": state_sig,
            "dirs_sig": dirs_sig,
            "checked_at": now,
            "matched": matched,
        }
    return matched


def sync_worker_definitions(
    *, cloud_url: str, token: str, data_dir: Path | str | None = None,
    sharecode: str | None = None,
    manifest: dict[str, Any] | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """把 worker 本机定义同步成云端当前版本 (新增/覆盖/删除云端已移除的定义)。

    清单未变化且本机文件大小与状态一致时直接跳过; 变更时下载云端定义归档并落盘校验。
    progress_cb 仅在确实需要下载/写入时回调, 报告 current/total/percent。
    """
    import httpx

    root = Path(data_dir or settings.data_dir).resolve()
    base = cloud_url.rstrip("/")
    client = httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0))
    headers = {"Authorization": f"Bearer {token}", "X-Worker-Token": token}
    try:
        if manifest is None:
            resp = client.get(
                build_worker_url(base, "/api/workers/definitions/manifest", sharecode, token),
                headers=headers,
            )
            resp.raise_for_status()
            manifest = resp.json()
        revision = str(manifest.get("revision") or "")
        if not revision:
            raise WorkerSyncError("策略定义清单缺少 revision")
        entries = _manifest_entries(manifest)

        if _manifest_matches_local(root, revision, entries):
            return {
                "revision": revision, "downloaded": 0, "removed": 0, "files": len(entries),
            }

        total = len(entries)

        def emit_progress(
            current: int, total_count: int, percent: float, detail: str,
        ) -> None:
            if progress_cb is not None:
                progress_cb({
                    "phase": "syncing_definitions",
                    "current": int(current),
                    "total": int(total_count),
                    "percent": round(float(percent), 1),
                    "detail": detail[:200],
                })

        emit_progress(0, total, 0.0, "下载策略定义")
        resp = client.get(
            build_worker_url(base, "/api/workers/definitions/archive", sharecode, token),
            headers=headers,
        )
        resp.raise_for_status()

        archive_progress_cb = None
        if progress_cb is not None:
            def archive_progress_cb(update: dict[str, Any]) -> None:
                current = int(update.get("current") or 0)
                total_count = int(update.get("total") or total)
                raw_percent = update.get("percent")
                percent = (
                    float(raw_percent) if raw_percent is not None
                    else (current * 100.0 / total_count if total_count else 0.0)
                )
                emit_progress(
                    current, total_count, percent,
                    str(update.get("detail") or "写入策略定义"),
                )

        try:
            applied = config_backup.apply_archive(
                resp.content, allow_overwrite=True,
                categories=DEFINITION_CATEGORIES, data_dir=root,
                progress_cb=archive_progress_cb,
            )
        except config_backup.ConfigBackupError as exc:
            raise WorkerSyncError(f"策略定义归档无效: {exc}") from exc
        failures = [
            f"{cat.get('key')}: {item.get('file')} {item.get('error')}"
            for cat in applied.get("categories") or []
            for item in cat.get("failed") or []
        ]
        if failures:
            raise WorkerSyncError("策略定义同步失败: " + "; ".join(failures)[:800])

        for rel, size, sha in entries:
            target = _resolve_target(root, rel)
            if (
                not target.is_file()
                or target.stat().st_size != size
                or _sha256_file(target) != sha
            ):
                raise WorkerSyncError(f"策略定义同步校验失败: {rel}")

        manifest_paths = {rel for rel, _, _ in entries}
        removed = 0
        for path in config_backup.definition_file_paths(root):
            rel = path.relative_to(root).as_posix()
            if rel in manifest_paths:
                continue
            target = _resolve_target(root, rel)
            try:
                target.unlink()
            except FileNotFoundError:
                continue
            removed += 1

        _state_path(root).parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(_state_path(root), json.dumps({
            "revision": revision,
            "files": {rel: {"size": size, "sha256": sha} for rel, size, sha in entries},
            "updated_at": time.time(),
        }, ensure_ascii=False), mode=0o600)
        invalidate_definition_match_cache(root)
        emit_progress(total, total, 100.0, "策略定义同步完成")
        logger.info(
            "worker definitions synced: revision=%s files=%d removed=%d",
            revision[:12], len(entries), removed,
        )
        return {
            "revision": revision, "downloaded": len(entries), "removed": removed,
            "files": len(entries),
        }
    finally:
        client.close()