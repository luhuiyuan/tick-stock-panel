"""服务器资源使用快照 (CPU / 内存 / 磁盘), 供前端运行状态展示。

- 内存以容器 cgroup 限额为准 (memory_budget 同 heavy_job_limiter 准入口径),
  同时保留系统口径与 cgroup 原始计数 (current/max/oom_kill)。
- CPU 使用非阻塞采样并节流, 避免每次轮询都阻塞 100ms; 容器有 cpu.max 配额时
  按配额折算, 进程 CPU 也按有效核数归一为 0~100%。
- 磁盘只对数据目录所在分区做 statvfs (不递归 du), 轮询开销可忽略。
"""
from __future__ import annotations

import os
import shutil
import threading
import time
from pathlib import Path
from typing import Any

import psutil

from app.services import resource_history as resource_metrics
from app.services.memory_budget import memory_budget

_CPU_SAMPLE_MIN_INTERVAL = 1.0
_cpu_lock = threading.Lock()
_cpu_sampled_at = 0.0
_cpu_percent = 0.0
_process = psutil.Process(os.getpid())


def _read_int(path: Path) -> int | None:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not text or text == "max":
        return None
    try:
        return int(text)
    except ValueError:
        return None


def _cgroup_file(name: str) -> Path | None:
    """定位 cgroup v2 当前进程所属层的文件, 找不到回退根目录。"""
    candidates: list[Path] = []
    try:
        for line in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3 and parts[0] == "0" and parts[1] == "":
                rel = parts[2].strip().lstrip("/")
                if rel:
                    candidates.append(Path("/sys/fs/cgroup") / rel / name)
    except OSError:
        pass
    candidates.append(Path("/sys/fs/cgroup") / name)
    for path in candidates:
        if path.exists():
            return path
    return None


def _cpu_quota_cores() -> float | None:
    return resource_metrics.cpu_quota_cores()


def _cpu_percent_throttled() -> float:
    global _cpu_sampled_at, _cpu_percent
    with _cpu_lock:
        now = time.monotonic()
        if _cpu_sampled_at and now - _cpu_sampled_at < _CPU_SAMPLE_MIN_INTERVAL:
            return _cpu_percent
        # interval=None 非阻塞: 返回距上次调用的平均占用; 首次调用返回 0.0
        _cpu_percent = float(psutil.cpu_percent(interval=None))
        _cpu_sampled_at = now
        return _cpu_percent


def _process_uptime_seconds() -> int:
    try:
        return max(0, int(time.time() - _process.create_time()))
    except psutil.Error:
        return 0


def _cgroup_oom_kill() -> int | None:
    path = _cgroup_file("memory.events")
    if path is None:
        return None
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "oom_kill":
                return int(parts[1])
    except (OSError, ValueError):
        return None
    return None


def _disk_snapshot(data_dir: Path | None) -> dict[str, Any]:
    target = data_dir if data_dir is not None else Path.cwd()
    try:
        probe = target if target.exists() else (target.parent if target.parent.exists() else Path.cwd())
        usage = shutil.disk_usage(probe)
        percent = round(usage.used / usage.total * 100, 1) if usage.total else 0.0
        return {
            "path": str(target),
            "total_bytes": int(usage.total),
            "used_bytes": int(usage.used),
            "free_bytes": int(usage.free),
            "percent": percent,
        }
    except OSError:
        return {
            "path": str(target),
            "total_bytes": None,
            "used_bytes": None,
            "free_bytes": None,
            "percent": None,
        }


def _cache_sizes(repo) -> dict[str, Any]:
    """仓库常驻缓存体积 (MB), 用于定位 OOM 时的内存大户。"""
    sizes: dict[str, Any] = {}

    def _mb(frame) -> float | None:
        if frame is None:
            return None
        try:
            import polars as pl

            if isinstance(frame, pl.DataFrame):
                return round(frame.estimated_size() / 1048576, 1) if not frame.is_empty() else 0.0
        except Exception:  # noqa: BLE001
            return None
        return None

    for key, attr in (
        ("history", "_enriched_history_cache"),
        ("today_snapshot", "_enriched_cache"),
        ("live_agg", "_live_agg_cache"),
        ("instruments", "_instruments_cache"),
        ("historical_shares", "_historical_shares_cache"),
    ):
        sizes[f"{key}_mb"] = _mb(getattr(repo, attr, None))
    prepared = getattr(repo, "_prepared_daily", None)
    if isinstance(prepared, dict):
        try:
            total = sum(
                part.estimated_size()
                for _, _, part in prepared.values()
                if hasattr(part, "estimated_size")
            )
            sizes["prepared_daily_mb"] = round(total / 1048576, 1)
            sizes["prepared_daily_entries"] = len(prepared)
        except Exception:  # noqa: BLE001
            pass
    return sizes


def system_resources_snapshot(data_dir: Path | None = None, repo=None) -> dict[str, Any]:
    """采集一份服务器资源快照; 任何单项读不到时该字段返回 None 而非报错。"""
    vm = psutil.virtual_memory()
    budget = memory_budget(vm)
    total = int(budget.total_bytes)
    available = int(budget.available_bytes)
    used = max(0, total - available)
    # memory.percent 展示实际占用 (匿名内存, 不可回收); used/available 仍是
    # memory.current 口径 (含 page cache), 另以 cgroup_percent 给出含缓存占比。
    breakdown = resource_metrics.cgroup_memory_breakdown()
    if breakdown is not None:
        anon_bytes, cache_bytes, _limit = breakdown
    else:
        anon_bytes, cache_bytes = used, 0
    memory_percent = round(min(100.0, max(0.0, anon_bytes / total * 100)), 1) if total else 0.0
    cgroup_percent = round(min(100.0, max(0.0, used / total * 100)), 1) if total else 0.0

    cpu_count = psutil.cpu_count(logical=True) or 1
    quota_cores = _cpu_quota_cores()
    effective_cores = min(cpu_count, quota_cores) if quota_cores else cpu_count
    try:
        process_raw = float(_process.cpu_percent(interval=None))
    except psutil.Error:
        process_raw = 0.0
    process_percent = round(min(100.0, process_raw / max(effective_cores, 0.01)), 1)

    rss = 0
    try:
        rss = int(_process.memory_info().rss)
    except psutil.Error:
        pass

    cgroup_current = resource_metrics.cgroup_memory_current_bytes()
    cgroup_max = resource_metrics.cgroup_memory_limit_bytes()
    history = resource_metrics.resource_history.snapshot()
    latest_cpu = resource_metrics.resource_history.latest_cpu_percent()
    cpu_percent = latest_cpu if latest_cpu is not None else round(_cpu_percent_throttled(), 1)

    return {
        "cpu": {
            "percent": cpu_percent,
            "count": cpu_count,
            "quota_cores": quota_cores,
            "process_percent": process_percent,
        },
        "memory": {
            "percent": memory_percent,
            "used_bytes": used,
            "available_bytes": available,
            "total_bytes": total,
            "anon_bytes": anon_bytes,
            "file_cache_bytes": cache_bytes,
            "cgroup_percent": cgroup_percent,
            "process_rss_bytes": rss,
            "system_total_bytes": int(vm.total),
            "system_available_bytes": int(vm.available),
            "system_percent": round(float(vm.percent), 1),
            "cgroup_current_bytes": cgroup_current,
            "cgroup_max_bytes": cgroup_max,
            "cgroup_oom_kill": _cgroup_oom_kill(),
        },
        "disk": _disk_snapshot(data_dir),
        "caches": _cache_sizes(repo) if repo is not None else None,
        "history": history,
        "uptime_seconds": _process_uptime_seconds(),
        "pid": os.getpid(),
        "collected_at": int(time.time()),
    }
