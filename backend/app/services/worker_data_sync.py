"""Remote worker data manifest and incremental file sync.

Reuses the existing DATA_DIR parquet tables.  No second cache directory: the
manifest hash cache lives under DATA_DIR/cache and the worker sync cursor under
DATA_DIR/worker/sync_state.json.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import stat
import threading
import time
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

from app.config import settings
from app.services.fs_utils import atomic_write_text

logger = logging.getLogger(__name__)

# Fixed first-phase table whitelist.  Deliberately excludes minute, ext_data,
# backtest_filter_data, caches and task results.
SYNC_TABLE_ROOTS: tuple[str, ...] = (
    "instruments",
    "kline_daily",
    "kline_daily_enriched",
    "adj_factor",
    "financials",
    "kline_index_daily",
)

_MANIFEST_TTL_SECONDS = 30.0
_MANIFEST_CACHE_VERSION = 1
_LOCK = threading.RLock()


class WorkerSyncError(RuntimeError):
    pass


def build_worker_url(
    base_url: str, path: str, sharecode: str | None = None, worker_token: str | None = None,
) -> str:
    """Join a cloud path and append WorkBuddy share credentials when configured.

    The share gateway requires ``sharecode`` on every request, including ones
    that already have a query string such as ``?success=true``.  It also strips
    the standard ``Authorization`` header, so in share-gateway mode the worker
    token is additionally passed as a query parameter and read by ``_bearer``.
    """
    url = f"{base_url.rstrip('/')}{path}"
    code = (sharecode or "").strip()
    if not code:
        return url
    parts = urlsplit(url)
    query = parse_qsl(parts.query, keep_blank_values=True)
    query.append(("sharecode", code))
    if worker_token:
        query.append(("worker_token", str(worker_token)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query), parts.fragment))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _cache_path(data_dir: Path) -> Path:
    return Path(data_dir) / "cache" / "worker_data_manifest.json"


def _sync_state_path(data_dir: Path) -> Path:
    return Path(data_dir) / "worker" / "sync_state.json"


def _iter_parquet_files(data_dir: Path) -> list[tuple[str, Path, os.stat_result]]:
    root = Path(data_dir).resolve()
    out: list[tuple[str, Path, os.stat_result]] = []
    for table in SYNC_TABLE_ROOTS:
        base = root / table
        if not base.is_dir() or base.is_symlink():
            continue
        for path in sorted(base.rglob("*.parquet")):
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                resolved = path.resolve(strict=True)
                if not resolved.is_relative_to(root):
                    continue
                rel = path.relative_to(root).as_posix()
                out.append((rel, path, path.stat()))
            except OSError:
                continue
    return out


def _load_cache(data_dir: Path) -> dict[str, Any]:
    path = _cache_path(data_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"version": _MANIFEST_CACHE_VERSION, "files": {}}
    if not isinstance(raw, dict) or raw.get("version") != _MANIFEST_CACHE_VERSION:
        return {"version": _MANIFEST_CACHE_VERSION, "files": {}}
    return raw


def _compute_revision(tables: dict[str, Any]) -> str:
    digest = hashlib.sha256()
    for table in sorted(tables):
        for entry in tables[table]["files"]:
            digest.update(f"{entry['path']}\0{entry['size']}\0{entry['sha256']}\n".encode())
    return digest.hexdigest()


def revision_from_files(files: dict[str, Any]) -> str:
    """Compute a manifest revision from {relpath: {size, sha256}} entries."""
    tables: dict[str, list[dict[str, Any]]] = {table: [] for table in SYNC_TABLE_ROOTS}
    for rel, entry in files.items():
        if not isinstance(rel, str) or not isinstance(entry, dict):
            continue
        table = rel.split("/", 1)[0]
        if table not in tables:
            continue
        size = entry.get("size")
        sha = entry.get("sha256")
        if not isinstance(size, int) or not isinstance(sha, str):
            continue
        tables[table].append({"path": rel, "size": size, "sha256": sha})
    payload = {
        table: {"files": sorted(items, key=lambda item: item["path"])}
        for table, items in tables.items()
    }
    return _compute_revision(payload)


def write_sync_state(data_dir: Path | str, *, revision: str, files: dict[str, Any]) -> None:
    """Seed worker sync state, e.g. after restoring a complete data backup."""
    if not isinstance(revision, str) or not revision:
        raise WorkerSyncError("同步状态缺少 revision")
    _save_sync_state(Path(data_dir).resolve(), {
        "revision": revision,
        "files": files,
        "updated_at": time.time(),
    })


def invalidate_sync_state(data_dir: Path | str) -> None:
    """Drop local sync state and manifest hash cache after changing data files."""
    root = Path(data_dir).resolve()
    _sync_state_path(root).unlink(missing_ok=True)
    _cache_path(root).unlink(missing_ok=True)


def build_manifest(data_dir: Path | str | None = None) -> dict[str, Any]:
    """Scan fixed table roots, reusing cached sha256 for unchanged files."""
    root = Path(data_dir or settings.data_dir).resolve()
    with _LOCK:
        cache = _load_cache(root)
        cached_files = cache.get("files") if isinstance(cache.get("files"), dict) else {}
        new_files: dict[str, dict[str, Any]] = {}
        tables: dict[str, list[dict[str, Any]]] = {table: [] for table in SYNC_TABLE_ROOTS}
        for rel, path, st in _iter_parquet_files(root):
            table = rel.split("/", 1)[0]
            old = cached_files.get(rel)
            sha = None
            if isinstance(old, dict) and old.get("size") == st.st_size and old.get("mtime_ns") == st.st_mtime_ns:
                candidate = old.get("sha256")
                if isinstance(candidate, str) and len(candidate) == 64:
                    sha = candidate
            if sha is None:
                sha = _sha256_file(path)
            new_files[rel] = {"size": st.st_size, "mtime_ns": st.st_mtime_ns, "sha256": sha}
            tables.setdefault(table, []).append({"path": rel, "size": st.st_size, "sha256": sha})
        table_payload = {}
        for table in SYNC_TABLE_ROOTS:
            files = sorted(tables.get(table, []), key=lambda item: item["path"])
            table_payload[table] = {"files": files}
        revision = _compute_revision(table_payload)
        manifest = {
            "revision": revision,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "tables": table_payload,
        }
        cache_path = _cache_path(root)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        atomic_write_text(cache_path, json.dumps({
            "version": _MANIFEST_CACHE_VERSION,
            "generated_at": manifest["generated_at"],
            "revision": revision,
            "files": new_files,
            "manifest": manifest,
        }, ensure_ascii=False))
        return manifest


def get_manifest(*, force: bool = False, data_dir: Path | str | None = None, max_age_seconds: float = _MANIFEST_TTL_SECONDS) -> dict[str, Any]:
    root = Path(data_dir or settings.data_dir).resolve()
    with _LOCK:
        cache = _load_cache(root)
        manifest = cache.get("manifest")
        generated = cache.get("generated_ts")
        if (
            not force
            and isinstance(manifest, dict)
            and isinstance(generated, (int, float))
            and time.time() - float(generated) <= max_age_seconds
        ):
            return manifest
        # Reuse cached hashes but always refresh the directory listing/revision.
        manifest = build_manifest(root)
        cache = _load_cache(root)
        cache["generated_ts"] = time.time()
        atomic_write_text(_cache_path(root), json.dumps(cache, ensure_ascii=False))
        return manifest


def current_manifest_revision(data_dir: Path | str | None = None) -> str:
    return str(get_manifest(data_dir=data_dir).get("revision") or "")


def manifest_file_paths(manifest: dict[str, Any]) -> set[str]:
    out: set[str] = set()
    for table in (manifest.get("tables") or {}).values():
        for entry in table.get("files") or []:
            if isinstance(entry, dict) and isinstance(entry.get("path"), str):
                out.add(entry["path"])
    return out


def manifest_entry(manifest: dict[str, Any], rel: str) -> dict[str, Any] | None:
    for table in (manifest.get("tables") or {}).values():
        for entry in table.get("files") or []:
            if entry.get("path") == rel:
                return entry
    return None


def _safe_local_path(root: Path, rel: str) -> Path:
    if not isinstance(rel, str) or not rel or rel.startswith("/") or rel.startswith("\\") or ".." in Path(rel).parts:
        raise WorkerSyncError("非法同步路径")
    base = root.resolve()
    target = (base / rel).resolve(strict=False)
    if not target.is_relative_to(base):
        raise WorkerSyncError("非法同步路径")
    return target


def _manifest_local_path(root: Path, rel: str) -> Path:
    """清单内 parquet 相对路径校验后直接拼到已解析 root，避免逐条 Path.resolve。"""
    if not isinstance(rel, str) or not rel or rel.startswith("/") or rel.startswith("\\") or ".." in Path(rel).parts:
        raise WorkerSyncError("非法同步路径")
    first = PurePosixPath(rel).parts[0] if PurePosixPath(rel).parts else ""
    if first not in SYNC_TABLE_ROOTS:
        raise WorkerSyncError("非法同步路径")
    return root / rel


def _load_sync_state(data_dir: Path) -> dict[str, Any]:
    try:
        raw = json.loads(_sync_state_path(data_dir).read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_sync_state(data_dir: Path, state: dict[str, Any]) -> None:
    path = _sync_state_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(state, ensure_ascii=False, indent=2), mode=0o600)


def sync_worker_data(
    *, cloud_url: str, token: str, data_dir: Path | str | None = None,
    manifest: dict[str, Any] | None = None, sharecode: str | None = None,
    progress_cb: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Download missing/changed files from cloud manifest into DATA_DIR."""
    import httpx

    root = Path(data_dir or settings.data_dir).resolve()
    base = cloud_url.rstrip("/")
    client = httpx.Client(timeout=httpx.Timeout(120.0, connect=15.0))
    try:
        if manifest is None:
            resp = client.get(
                build_worker_url(base, "/api/workers/data/manifest", sharecode, token),
                headers={"Authorization": f"Bearer {token}", "X-Worker-Token": token},
            )
            resp.raise_for_status()
            manifest = resp.json()
        revision = str(manifest.get("revision") or "")
        if not revision:
            raise WorkerSyncError("manifest 缺少 revision")
        state = _load_sync_state(root)
        state_files = state.get("files") if isinstance(state.get("files"), dict) else {}
        new_files: dict[str, dict[str, Any]] = {}
        entries: list[tuple[str, int, str]] = []
        for table in (manifest.get("tables") or {}).values():
            for entry in table.get("files") or []:
                rel = entry.get("path")
                if not isinstance(rel, str):
                    continue
                entries.append((rel, int(entry.get("size") or 0), str(entry.get("sha256") or "")))
        total_entries = len(entries)
        state_matches_manifest = (
            state.get("revision") == revision
            and isinstance(state_files, dict)
            and len(state_files) == total_entries
            and all(
                isinstance(state_files.get(rel), dict)
                and state_files[rel].get("size") == size
                and state_files[rel].get("sha256") == sha
                for rel, size, sha in entries
            )
        )

        # 先按清单与本地 state 做差分：仅校验本地文件 stat（单次、无 resolve），
        # 真正需要下载的条目进入 pending；未变化条目不会刷进度条。
        pending: list[tuple[str, int, str]] = []
        skipped = 0
        for rel, size, sha in entries:
            target = _manifest_local_path(root, rel)
            cached = state_files.get(rel) if isinstance(state_files.get(rel), dict) else None
            try:
                st = target.stat()
                local_size = st.st_size if stat.S_ISREG(st.st_mode) else -1
            except OSError:
                local_size = -1
            if local_size == size:
                if cached and cached.get("sha256") == sha and cached.get("size") == size:
                    new_files[rel] = {"size": size, "sha256": sha}
                    skipped += 1
                    continue
                try:
                    if _sha256_file(target) == sha:
                        new_files[rel] = {"size": size, "sha256": sha}
                        skipped += 1
                        continue
                except OSError:
                    pass
            pending.append((rel, size, sha))

        total = len(pending) if pending else total_entries
        processed = 0

        def report(detail: str) -> None:
            if progress_cb is None:
                return
            try:
                progress_cb({
                    "phase": "syncing_data",
                    "current": processed,
                    "total": total,
                    "percent": round(processed * 100.0 / total, 1) if total else 100.0,
                    "detail": detail,
                })
            except Exception:  # progress must never break sync
                logger.debug("worker sync progress callback failed", exc_info=True)

        if not pending:
            if not state_matches_manifest:
                _save_sync_state(root, {"revision": revision, "files": new_files, "updated_at": time.time()})
            processed = total
            report("数据已是最新，跳过同步")
            return {
                "revision": revision, "downloaded": 0, "skipped": skipped, "files": len(new_files),
                "changed": 0,
            }

        report("准备同步数据")
        downloaded = 0
        for rel, size, sha in pending:
            target = _safe_local_path(root, rel)
            encoded = quote(rel, safe="/")
            tmp = target.with_suffix(target.suffix + ".worker-tmp")
            target.parent.mkdir(parents=True, exist_ok=True)
            try:
                with client.stream(
                    "GET", build_worker_url(base, f"/api/workers/data/files/{encoded}", sharecode, token),
                    headers={"Authorization": f"Bearer {token}", "X-Worker-Token": token},
                ) as resp:
                    resp.raise_for_status()
                    with tmp.open("wb") as fh:
                        for chunk in resp.iter_bytes(1024 * 1024):
                            fh.write(chunk)
                if tmp.stat().st_size != size or _sha256_file(tmp) != sha:
                    raise WorkerSyncError(f"文件校验失败: {rel}")
                os.replace(tmp, target)
                new_files[rel] = {"size": size, "sha256": sha}
                downloaded += 1
                processed += 1
                report(rel)
            finally:
                tmp.unlink(missing_ok=True)
        _save_sync_state(root, {"revision": revision, "files": new_files, "updated_at": time.time()})
        report("同步数据完成")
        return {
            "revision": revision, "downloaded": downloaded, "skipped": skipped,
            "files": len(new_files), "changed": downloaded,
        }
    finally:
        client.close()


def local_data_revision(data_dir: Path | str | None = None) -> str | None:
    state = _load_sync_state(Path(data_dir or settings.data_dir).resolve())
    revision = state.get("revision")
    return str(revision) if isinstance(revision, str) and revision else None
