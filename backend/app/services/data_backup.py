"""行情数据备份与恢复：把行情 parquet 数据打包成 ZIP，并能安全导回。

只处理「数据」页存储卡列出的行情本体：

    instruments / kline_daily / adj_factor / kline_daily_enriched /
    kline_index_daily / kline_minute / financials / ext_data

不含 cache、回测任务与结果、日志、研究产出；配置类数据走 config_backup。
备份包同时携带 worker 同步元信息（sync），恢复完整同步表后可直接续用
worker 同步状态，避免恢复完又完整同步一遍。

安全边界：ZIP 条目只允许 manifest.json 与上述目录前缀，拒绝绝对路径、`..`、
符号链接与未知目录；单条目 / 总解压量 / 条目数均有上限；写盘先落 `.tmp`
再 ``os.replace``，单个分区不会半写。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Callable, Iterable
from zoneinfo import ZoneInfo

import polars as pl

from app.services.worker_data_sync import (
    SYNC_TABLE_ROOTS,
    invalidate_sync_state,
    revision_from_files,
    write_sync_state,
)

logger = logging.getLogger(__name__)

FORMAT = "tick-stock-panel/data-backup"
FORMAT_VERSION = 1
WORK_DIR = "_backup_tmp"
MANIFEST = "manifest.json"

MAX_UPLOAD_BYTES = 4 * 1024**3
MAX_ENTRY_BYTES = 1024**3
MAX_TOTAL_BYTES = 4 * 1024**3
MAX_ENTRIES = 30000
MAX_MANIFEST_BYTES = 16 * 1024 * 1024
MIN_FREE_BYTES = 512 * 1024**2

Progress = Callable[[str, int, int, int], None]
"""progress(phase, done, total, bytes_written)"""


class BackupError(RuntimeError):
    """备份包不合法或无法完成。"""


class BackupCancelled(BackupError):
    """任务被取消。"""


@dataclass(frozen=True)
class TableSpec:
    key: str
    label: str
    root: str
    kind: str  # single | partition | tree
    primary: tuple[str, ...] = ()


TABLES: tuple[TableSpec, ...] = (
    TableSpec("instruments", "个股维表", "instruments", "single", ("symbol",)),
    TableSpec("daily", "日 K", "kline_daily", "partition", ("symbol", "date")),
    TableSpec("adj_factor", "除权因子", "adj_factor", "single", ("symbol", "trade_date")),
    TableSpec("enriched", "Enriched", "kline_daily_enriched", "partition", ("symbol", "date")),
    TableSpec("index_daily", "指数日 K", "kline_index_daily", "partition", ("symbol", "date")),
    TableSpec("minute", "分钟 K", "kline_minute", "partition", ("symbol", "datetime")),
    TableSpec("financials", "财务数据", "financials", "tree"),
    TableSpec("ext_data", "扩展数据", "ext_data", "tree"),
)
TABLE_BY_KEY = {spec.key: spec for spec in TABLES}
ROOT_TO_KEY = {spec.root: spec.key for spec in TABLES}
SYNC_ROOT_SET = frozenset(SYNC_TABLE_ROOTS)
SYNC_KEYS = frozenset(spec.key for spec in TABLES if spec.root in SYNC_ROOT_SET)


def selected_specs(keys: Iterable[str] | None) -> list[TableSpec]:
    """按前端勾选返回表定义；空/None 视为全选，未知键丢弃。"""
    if keys is None:
        return list(TABLES)
    wanted = {str(key) for key in keys}
    return [spec for spec in TABLES if spec.key in wanted]


def archive_filename() -> str:
    stamp = datetime.now(ZoneInfo("Asia/Shanghai")).strftime("%Y%m%d-%H%M")
    return f"tick-stock-data-{stamp}.zip"


def work_root(data_dir: Path) -> Path:
    return Path(data_dir) / WORK_DIR


def cleanup_stale(data_dir: Path, *, hours: float = 24.0) -> int:
    """清理超时的临时任务目录，返回删除数量。"""
    root = work_root(data_dir)
    if not root.is_dir():
        return 0
    cutoff = datetime.now().timestamp() - hours * 3600
    removed = 0
    for child in root.iterdir():
        try:
            if child.is_dir() and child.stat().st_mtime < cutoff:
                shutil.rmtree(child, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def sweep_orphans(data_dir: Path, alive: set[str], *, grace: float = 600.0) -> int:
    """删除不归属于任何内存任务的打包目录。

    进程重启后任务表清空，磁盘上的包已经没人能下载，留着只是占 1.6GB；
    只清理超过 grace 秒的目录，避免误删正在写入的那一个。上传目录不动。
    """
    root = work_root(data_dir)
    if not root.is_dir():
        return 0
    cutoff = time.time() - grace
    removed = 0
    for child in root.iterdir():
        if not child.is_dir() or child.name in alive or child.name == "uploads":
            continue
        try:
            if child.stat().st_mtime >= cutoff:
                continue
        except OSError:
            continue
        shutil.rmtree(child, ignore_errors=True)
        removed += 1
    return removed


# ── 扫描 ──────────────────────────────────────────────────


def _iter_files(data_dir: Path, spec: TableSpec) -> list[Path]:
    root = Path(data_dir) / spec.root
    if not root.is_dir():
        return []
    files: list[Path] = []
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(data_dir)
        if any(part.startswith(".") for part in rel.parts):
            continue
        if path.name.endswith((".tmp", ".lock", ".part")):
            continue
        files.append(path)
    return files


def _rel(path: Path, data_dir: Path) -> str:
    return path.relative_to(data_dir).as_posix()


def _root_has_parquet(data_dir: Path, root: str) -> bool:
    base = Path(data_dir) / root
    if not base.is_dir():
        return False
    return next((p for p in base.rglob("*.parquet") if p.is_file() and not p.is_symlink()), None) is not None


def _partition_day(rel: str) -> str | None:
    for part in PurePosixPath(rel).parts:
        if part.startswith("date=") and len(part) == 15:
            value = part[5:]
            if value[4] == "-" and value[7] == "-":
                return value
    return None


def _num_rows(path: Path) -> int:
    try:
        import pyarrow.parquet as pq

        return int(pq.ParquetFile(path).metadata.num_rows)
    except Exception:  # noqa: BLE001 - 行数只用于展示
        return 0


def schema_digest(path: Path) -> tuple[str, list[str]]:
    """返回 (schema 摘要, 列名列表)；读不到时返回 ("", [])。"""
    try:
        mapping = pl.read_parquet_schema(path)
    except Exception:  # noqa: BLE001
        return "", []
    items = sorted((str(name), str(dtype)) for name, dtype in mapping.items())
    digest = hashlib.sha256(json.dumps(items, ensure_ascii=False).encode()).hexdigest()[:16]
    return digest, [name for name, _ in items]


def _table_stat(spec: TableSpec, files: list[Path], *, with_rows: bool = False) -> dict:
    total = 0
    days: list[str] = []
    rows = 0
    for path in files:
        try:
            total += path.stat().st_size
        except OSError:
            continue
        day = _partition_day(path.as_posix())
        if day:
            days.append(day)
        if with_rows:
            rows += _num_rows(path)
    stat: dict = {"files": len(files), "bytes": total}
    if with_rows:
        stat["rows"] = rows
    if days:
        stat["range"] = [min(days), max(days)]
    return stat


def estimate(data_dir: Path, keys: Iterable[str] | None = None) -> dict:
    """各表文件数 / 字节 / 日期范围，附磁盘余量。"""
    data_dir = Path(data_dir)
    tables = []
    for spec in selected_specs(keys):
        files = _iter_files(data_dir, spec)
        stat = _table_stat(spec, files)
        tables.append({"key": spec.key, "label": spec.label, **stat})
    return {
        "tables": tables,
        "total_files": sum(item["files"] for item in tables),
        "total_bytes": sum(item["bytes"] for item in tables),
        "free_bytes": shutil.disk_usage(data_dir).free,
    }


# ── 导出 ──────────────────────────────────────────────────


def build_archive(
    data_dir: Path,
    keys: Iterable[str] | None,
    out: Path,
    *,
    progress: Progress | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict:
    """把勾选的数据打包到 out，返回 manifest。"""
    data_dir = Path(data_dir)
    specs = selected_specs(keys)
    entries: list[tuple[TableSpec, Path, str]] = []
    for spec in specs:
        for path in _iter_files(data_dir, spec):
            entries.append((spec, path, _rel(path, data_dir)))
    total = len(entries)
    if total == 0:
        raise BackupError("所选数据为空，没有可备份的文件")

    _report(progress, "scanning", 0, total, 0)
    stats: dict[str, dict] = {}
    enriched_schema: tuple[str, list[str]] = ("", [])
    for index, (spec, path, rel) in enumerate(entries, start=1):
        _check_cancel(should_cancel)
        stat = stats.setdefault(spec.key, {"files": 0, "bytes": 0, "rows": 0, "_days": []})
        try:
            stat["bytes"] += path.stat().st_size
        except OSError:
            pass
        stat["files"] += 1
        stat["rows"] += _num_rows(path)
        day = _partition_day(rel)
        if day:
            stat["_days"].append(day)
        if spec.key == "enriched" and not enriched_schema[0] and path.suffix == ".parquet":
            enriched_schema = schema_digest(path)
        if index % 200 == 0:
            _report(progress, "scanning", index, total, 0)

    manifest_tables: dict[str, dict] = {}
    for spec in specs:
        stat = stats.get(spec.key)
        if not stat:
            continue
        days = stat.pop("_days")
        if days:
            stat["range"] = [min(days), max(days)]
        manifest_tables[spec.key] = {"label": spec.label, **stat}
    if enriched_schema[0]:
        manifest_tables["enriched"]["schema_hash"] = enriched_schema[0]
        manifest_tables["enriched"]["columns"] = enriched_schema[1]

    manifest = {
        "format": FORMAT,
        "format_version": FORMAT_VERSION,
        "created_at": datetime.now(ZoneInfo("Asia/Shanghai")).isoformat(timespec="seconds"),
        "app_version": _app_version(),
        "tables": manifest_tables,
        "total_files": total,
        "total_bytes": sum(item["bytes"] for item in manifest_tables.values()),
    }

    selected_roots = {spec.root for spec in specs}
    sync_complete = all(
        root in selected_roots or not _root_has_parquet(data_dir, root)
        for root in SYNC_TABLE_ROOTS
    )
    sync_files: dict[str, dict] = {}

    out.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    try:
        # parquet 本身已压缩，deflate 只能再省几个点，却要多花一倍时间。
        with zipfile.ZipFile(out, "w", zipfile.ZIP_STORED, allowZip64=True) as archive:
            for index, (_spec, path, rel) in enumerate(entries, start=1):
                _check_cancel(should_cancel)
                root = rel.split("/", 1)[0]
                if sync_complete and root in SYNC_ROOT_SET and rel.endswith(".parquet"):
                    info = zipfile.ZipInfo.from_file(path, arcname=rel)
                    info.compress_type = zipfile.ZIP_STORED
                    digest = hashlib.sha256()
                    file_size = 0
                    with path.open("rb") as source, archive.open(info, "w", force_zip64=True) as sink:
                        while chunk := source.read(1 << 20):
                            digest.update(chunk)
                            file_size += len(chunk)
                            sink.write(chunk)
                    sync_files[rel] = {"size": file_size, "sha256": digest.hexdigest()}
                    written += file_size
                else:
                    archive.write(path, arcname=rel)
                    try:
                        written += path.stat().st_size
                    except OSError:
                        pass
                if index % 20 == 0 or index == total:
                    _report(progress, "packing", index, total, written)
            if sync_complete:
                manifest["sync"] = {
                    "version": 1,
                    "revision": revision_from_files(sync_files),
                    "files": sync_files,
                }
            archive.writestr(MANIFEST, json.dumps(manifest, ensure_ascii=False, indent=2))
    except BaseException:
        out.unlink(missing_ok=True)
        raise
    _report(progress, "packing", total, total, written)
    return manifest


def _app_version() -> str:
    try:
        from app import __version__

        return str(__version__ or "")
    except Exception:  # noqa: BLE001
        return ""


def _report(progress: Progress | None, phase: str, done: int, total: int, size: int) -> None:
    if progress is not None:
        try:
            progress(phase, done, total, size)
        except Exception:  # noqa: BLE001 - 进度回调不能影响主流程
            pass


def _check_cancel(should_cancel: Callable[[], bool] | None) -> None:
    if should_cancel is not None and should_cancel():
        raise BackupCancelled("任务已取消")


# ── 包检查 ────────────────────────────────────────────────


def _normalize(name: str) -> str:
    """校验并规范化 ZIP 条目路径，返回相对 data_dir 的 posix 路径。"""
    raw = name.replace("\\", "/")
    if raw.startswith("/") or (len(raw) > 1 and raw[1] == ":"):
        raise BackupError(f"备份包含绝对路径：{name}")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if any(part == ".." for part in parts):
        raise BackupError(f"备份包含越界路径：{name}")
    if not parts:
        raise BackupError("备份包含空路径")
    return "/".join(parts)


def read_manifest(archive: zipfile.ZipFile) -> dict:
    try:
        info = archive.getinfo(MANIFEST)
    except KeyError as exc:
        raise BackupError("备份缺少 manifest.json，不是行情数据备份包") from exc
    if info.file_size > MAX_MANIFEST_BYTES:
        raise BackupError("manifest.json 异常过大")
    try:
        manifest = json.loads(archive.read(info))
    except (ValueError, UnicodeDecodeError) as exc:
        raise BackupError(f"manifest.json 解析失败：{exc}") from exc
    if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
        raise BackupError("不是本系统的行情数据备份包")
    if int(manifest.get("format_version") or 0) > FORMAT_VERSION:
        raise BackupError("备份包版本高于当前程序，请先升级后再恢复")
    return manifest


def inspect_archive(data_dir: Path, archive_path: Path) -> dict:
    """解析备份包并给出预览：各表文件数/字节/冲突、依赖与 schema 警告。"""
    data_dir = Path(data_dir)
    if not archive_path.is_file():
        raise BackupError("备份文件不存在")
    try:
        archive = zipfile.ZipFile(archive_path)
    except zipfile.BadZipFile as exc:
        raise BackupError("文件不是有效的 ZIP 备份包") from exc

    with archive:
        manifest = read_manifest(archive)
        infos = [info for info in archive.infolist() if not info.is_dir()]
        if len(infos) > MAX_ENTRIES:
            raise BackupError(f"备份条目数超过上限（{MAX_ENTRIES}）")
        total_bytes = 0
        tables: dict[str, dict] = {}
        days: dict[str, list[str]] = {}
        for info in infos:
            name = _normalize(info.filename)
            if name == MANIFEST:
                continue
            head = PurePosixPath(name).parts[0]
            key = ROOT_TO_KEY.get(head)
            if key is None:
                raise BackupError(f"备份包含未知目录：{head}")
            if info.file_size > MAX_ENTRY_BYTES:
                raise BackupError(f"单个文件超过 1GB：{name}")
            total_bytes += info.file_size
            if total_bytes > MAX_TOTAL_BYTES:
                raise BackupError("解压总量超过 4GB 上限")
            stat = tables.setdefault(key, {"key": key, "label": TABLE_BY_KEY[key].label,
                                          "files": 0, "bytes": 0, "conflicts": 0})
            stat["files"] += 1
            stat["bytes"] += info.file_size
            if (data_dir / name).exists():
                stat["conflicts"] += 1
            day = _partition_day(name)
            if day:
                days.setdefault(key, []).append(day)

    selected = {item["key"] for item in tables.values()}
    warnings = _consistency_warnings(data_dir, manifest, selected, days)
    return {
        "manifest": manifest,
        "created_at": manifest.get("created_at", ""),
        "app_version": manifest.get("app_version", ""),
        "format_version": manifest.get("format_version"),
        "tables": [tables[spec.key] for spec in TABLES if spec.key in tables],
        "total_files": sum(item["files"] for item in tables.values()),
        "total_bytes": total_bytes,
        "warnings": warnings,
    }


def _consistency_warnings(data_dir: Path, manifest: dict, selected: set[str],
                          days: dict[str, list[str]]) -> list[str]:
    warnings: list[str] = []
    for key in ("enriched", "minute"):
        if key not in selected:
            continue
        if key == "enriched" and not {"daily", "adj_factor"} <= selected:
            warnings.append("包含 Enriched，但没带日 K 或除权因子：恢复后指标可能与价格不一致，建议同批恢复。")
    if "daily" in selected and "enriched" not in selected:
        warnings.append("包含日 K 但没有 Enriched：恢复后 Enriched 会落后于日 K，需要重算。")
    if "enriched" in selected:
        packed = (manifest.get("tables") or {}).get("enriched") or {}
        packed_hash = packed.get("schema_hash")
        local_hash = ""
        root = data_dir / "kline_daily_enriched"
        if root.is_dir():
            sample = next((p for p in sorted(root.rglob("*.parquet"))), None)
            if sample is not None:
                local_hash, _ = schema_digest(sample)
        if packed_hash and local_hash and packed_hash != local_hash:
            warnings.append("Enriched 列结构与当前版本不一致：该表会被跳过，请恢复后用「重算 Enriched」重建。")
    if "daily" in selected and days.get("daily"):
        warnings.append(f"日 K 覆盖 {min(days['daily'])} ~ {max(days['daily'])}；备份范围外的本地日期不受影响。")
    return warnings


# ── 恢复 ──────────────────────────────────────────────────


def apply_archive(
    data_dir: Path,
    archive_path: Path,
    keys: Iterable[str] | None,
    mode: str = "replace",
    *,
    work_dir: Path | None = None,
    progress: Progress | None = None,
    should_cancel: Callable[[], bool] | None = None,
) -> dict:
    """把备份写入本机。

    mode="replace"：包内分区整文件替换（默认，快）；
    mode="merge"：与本地按主键合并，备份行优先，保留本地独占行。
    """
    if mode not in {"replace", "merge"}:
        raise BackupError(f"未知恢复模式：{mode}")
    data_dir = Path(data_dir)
    specs = {spec.key: spec for spec in selected_specs(keys)}
    if not specs:
        raise BackupError("没有勾选要恢复的数据")

    work_dir = Path(work_dir or (work_root(data_dir) / "apply"))
    staging_root = work_dir / "staging"
    rollback_root = work_dir / "rollback"
    if staging_root.exists():
        shutil.rmtree(staging_root, ignore_errors=True)
    staging_root.mkdir(parents=True, exist_ok=True)

    try:
        archive = zipfile.ZipFile(archive_path)
    except zipfile.BadZipFile as exc:
        raise BackupError("文件不是有效的 ZIP 备份包") from exc

    result: dict = {"mode": mode, "written": 0, "merged": 0, "rows": 0,
                    "skipped": 0, "failed": [], "tables": {}, "skipped_tables": []}
    cancelled = False
    try:
        with archive:
            manifest = read_manifest(archive)
            infos = [info for info in archive.infolist()
                     if not info.is_dir() and _normalize(info.filename) != MANIFEST]

            schema_guard = _enriched_schema_guard(data_dir, manifest)
            if schema_guard and "enriched" in specs:
                specs.pop("enriched")
                result["skipped_tables"].append({"key": "enriched", "reason": schema_guard})

            wanted: list[tuple[TableSpec, zipfile.ZipInfo]] = []
            for info in infos:
                head = PurePosixPath(_normalize(info.filename)).parts[0]
                key = ROOT_TO_KEY.get(head)
                if key is not None and key in specs:
                    wanted.append((specs[key], info))
            total = len(wanted)
            _report(progress, "restoring", 0, total, 0)

            for index, (spec, info) in enumerate(wanted, start=1):
                _check_cancel(should_cancel)
                name = _normalize(info.filename)
                target = data_dir / name
                bucket = result["tables"].setdefault(
                    spec.key, {"label": spec.label, "written": 0, "merged": 0, "rows": 0, "failed": 0})
                try:
                    rows, merged = _restore_one(archive, info, target, spec, mode,
                                                staging_root, rollback_root)
                    result["written"] += 1
                    bucket["written"] += 1
                    bucket["rows"] += rows
                    result["rows"] += rows
                    if merged:
                        result["merged"] += 1
                        bucket["merged"] += 1
                except BackupCancelled:
                    cancelled = True
                    raise
                except Exception as exc:  # noqa: BLE001 - 单个分区失败不拖垮整批
                    logger.warning("恢复 %s 失败: %s", name, exc)
                    bucket["failed"] += 1
                    if len(result["failed"]) < 20:
                        result["failed"].append({"name": name, "error": str(exc)})
                if index % 20 == 0 or index == total:
                    _report(progress, "restoring", index, total, 0)
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)
        if not cancelled and not result["failed"]:
            shutil.rmtree(rollback_root, ignore_errors=True)

    result["rollback_dir"] = str(rollback_root) if rollback_root.exists() else ""
    if not cancelled and (set(result["tables"]) & SYNC_KEYS):
        invalidate_sync_state(data_dir)
        sync_meta = manifest.get("sync") if isinstance(manifest, dict) else None
        sync_files = sync_meta.get("files") if isinstance(sync_meta, dict) else None
        revision = sync_meta.get("revision") if isinstance(sync_meta, dict) else None
        if (
            mode == "replace"
            and not result["failed"]
            and not result["skipped_tables"]
            and isinstance(sync_meta, dict)
            and sync_meta.get("version") == 1
            and isinstance(revision, str) and revision
            and isinstance(sync_files, dict)
            and all(
                rel.split("/", 1)[0] in {spec.root for spec in specs.values()}
                for rel in sync_files if isinstance(rel, str) and "/" in rel
            )
            and revision_from_files(sync_files) == revision
        ):
            write_sync_state(data_dir, revision=revision, files=sync_files)
            result["sync_state"] = "restored"
        else:
            result["sync_state"] = "invalidated"
    return result


def _enriched_schema_guard(data_dir: Path, manifest: dict) -> str:
    """包内 Enriched 与本地列结构不一致时返回原因，让调用方跳过该表。"""
    packed = (manifest.get("tables") or {}).get("enriched") or {}
    packed_hash = packed.get("schema_hash")
    if not packed_hash:
        return ""
    root = data_dir / "kline_daily_enriched"
    sample = next((p for p in sorted(root.rglob("*.parquet"))), None) if root.is_dir() else None
    if sample is None:
        return ""  # 新机器没有参照，按包内结构直接落盘
    local_hash, _ = schema_digest(sample)
    if local_hash and local_hash != packed_hash:
        return "Enriched 列结构与当前版本不一致，已跳过；请恢复后重算"
    return ""


def _restore_one(
    archive: zipfile.ZipFile,
    info: zipfile.ZipInfo,
    target: Path,
    spec: TableSpec,
    mode: str,
    staging_root: Path,
    rollback_root: Path,
) -> tuple[int, bool]:
    """落盘单个条目，返回 (行数, 是否走了合并)。"""
    name = _normalize(info.filename)
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = staging_root / name
    staging.parent.mkdir(parents=True, exist_ok=True)
    with archive.open(info) as source, open(staging, "wb") as sink:
        shutil.copyfileobj(source, sink, 1 << 20)

    merged = False
    rows = 0
    if target.exists() and mode == "merge" and spec.kind != "tree":
        try:
            incoming = pl.read_parquet(staging)
            local = pl.read_parquet(target)
            rows = incoming.height
            frame = pl.concat([local, incoming], how="diagonal_relaxed")
            frame = frame.unique(subset=list(spec.primary), keep="last")
            frame = frame.sort(list(spec.primary))
            frame.write_parquet(staging)
            merged = True
        except Exception as exc:  # noqa: BLE001 - 结构冲突时退回整文件覆盖
            logger.info("合并 %s 失败，改为覆盖：%s", name, exc)
            merged = False
            rows = 0

    if target.exists() and spec.kind != "tree":
        backup = rollback_root / name
        backup.parent.mkdir(parents=True, exist_ok=True)
        os.replace(target, backup)
    os.replace(staging, target)
    return rows, merged
