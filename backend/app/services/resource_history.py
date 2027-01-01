"""服务器资源历史采样 (CPU / 内存): 供「运行状态」卡片绘制近 30 分钟趋势。

- 后台 daemon 线程每 5s 采样一次, 环形缓冲保留近 30 分钟样本, 无外部依赖。
- CPU 用 cgroup v2 ``cpu.stat`` 的 ``usage_usec`` 差值, 除以经过时间与
  ``cpu.max`` 配额核数, 得到相对容器可分配算力的 0~100% 占用; 无 cgroup 时
  回退宿主 psutil 采样。
- 内存从 cgroup ``memory.stat`` 取 ``anon`` / ``file`` 字节数, 按 ``memory.max``
  折算百分比: anon 为不可回收的实际占用, file 为可回收的 page cache。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

SAMPLE_INTERVAL_SECONDS = 5.0
WINDOW_SECONDS = 1800
MAX_POINTS = int(WINDOW_SECONDS // SAMPLE_INTERVAL_SECONDS) + 1


def _cgroup_dirs() -> list[Path]:
    """当前进程所属 cgroup 目录及其祖先 (从叶子到挂载根), 用于合并分层限额。

    容器内 ``/proc/self/cgroup`` 可能指向子 cgroup (如 ``/init.scope``), 而实际
    限额设在更上层 (``/`` 挂载根); 只看叶子目录会把有限额误判为 ``max``。
    """
    root = Path("/sys/fs/cgroup")
    dirs: list[Path] = []
    try:
        for line in Path("/proc/self/cgroup").read_text(encoding="utf-8").splitlines():
            parts = line.split(":", 2)
            if len(parts) == 3 and parts[0] == "0" and parts[1] == "":
                rel = parts[2].strip().strip("/")
                if not rel or ".." in rel.split("/"):
                    continue
                current = root / rel
                while True:
                    dirs.append(current)
                    if current == root or current.parent == current:
                        break
                    current = current.parent
    except OSError:
        pass
    if root not in dirs:
        dirs.append(root)
    seen: set[Path] = set()
    ordered: list[Path] = []
    for directory in dirs:
        if directory not in seen:
            seen.add(directory)
            ordered.append(directory)
    return ordered


def cgroup_file(name: str) -> Path | None:
    """定位当前进程所属 cgroup 层的文件 (叶子优先), 找不到回退根目录。"""
    for directory in _cgroup_dirs():
        path = directory / name
        try:
            if path.exists():
                return path
        except OSError:
            continue
    return None


def _cgroup_files(name: str):
    for directory in _cgroup_dirs():
        path = directory / name
        try:
            if path.exists():
                yield path
        except OSError:
            continue


def _read_text(path: Path | None) -> str | None:
    if path is None:
        return None
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def cpu_quota_cores() -> float | None:
    """容器 CPU 配额 (核); 沿 cgroup 祖先取最紧限额, 未设置或无法解析返回 None。"""
    cores: float | None = None
    for path in _cgroup_files("cpu.max"):
        text = _read_text(path)
        if text is None:
            continue
        quota_raw, _, period_raw = text.strip().partition(" ")
        if quota_raw == "max":
            continue
        try:
            quota = int(quota_raw)
            period = int(period_raw) if period_raw.strip() else 100_000
        except ValueError:
            continue
        if quota <= 0 or period <= 0:
            continue
        value = round(quota / period, 2)
        cores = value if cores is None else min(cores, value)
    return cores


def cgroup_memory_current_bytes() -> int | None:
    for path in _cgroup_files("memory.current"):
        text = _read_text(path)
        if text is None:
            continue
        try:
            value = int(text.strip())
        except ValueError:
            continue
        if value >= 0:
            return value
    return None


def cgroup_memory_limit_bytes() -> int | None:
    """沿 cgroup 祖先取最紧的内存上限 (与 memory_budget 口径一致)。"""
    limit: int | None = None
    for path in _cgroup_files("memory.max"):
        text = _read_text(path)
        if text is None:
            continue
        text = text.strip()
        if not text or text == "max":
            continue
        try:
            value = int(text)
        except ValueError:
            continue
        if value <= 0:
            continue
        limit = value if limit is None else min(limit, value)
    return limit


def _read_cpu_usage_usec() -> int | None:
    for path in _cgroup_files("cpu.stat"):
        text = _read_text(path)
        if text is None:
            continue
        for line in text.splitlines():
            parts = line.split()
            if len(parts) == 2 and parts[0] == "usage_usec":
                try:
                    return int(parts[1])
                except ValueError:
                    return None
    return None


def cgroup_memory_breakdown() -> tuple[int, int, int] | None:
    """返回 (anon_bytes, file_cache_bytes, limit_bytes); 非 cgroup 环境返回 None。"""
    limit = cgroup_memory_limit_bytes()
    if limit is None:
        return None
    for path in _cgroup_files("memory.stat"):
        text = _read_text(path)
        if text is None:
            continue
        anon: int | None = None
        cache: int | None = None
        for line in text.splitlines():
            parts = line.split()
            if len(parts) != 2:
                continue
            try:
                value = int(parts[1])
            except ValueError:
                continue
            if parts[0] == "anon":
                anon = value
            elif parts[0] == "file":
                cache = value
        if anon is not None and cache is not None:
            return anon, cache, limit
    return None


def sample_memory_percent() -> tuple[float | None, float]:
    """返回 (实际占用%, 可回收缓存%); 两者都以容器内存上限为分母。"""
    breakdown = cgroup_memory_breakdown()
    if breakdown is not None:
        anon, cache, limit = breakdown
        if limit <= 0:
            return None, 0.0
        return (
            round(min(100.0, max(0.0, anon / limit * 100)), 2),
            round(min(100.0, max(0.0, cache / limit * 100)), 2),
        )
    try:
        import psutil

        vm = psutil.virtual_memory()
    except Exception:  # noqa: BLE001
        return None, 0.0
    if not vm.total:
        return None, 0.0
    used = max(0, int(vm.total) - int(vm.available))
    return round(used / int(vm.total) * 100, 2), 0.0


def sample_cpu_percent_fallback() -> float | None:
    try:
        import psutil

        return round(float(psutil.cpu_percent(interval=None)), 2)
    except Exception:  # noqa: BLE001
        return None


class ResourceHistory:
    """近 30 分钟资源曲线环形缓冲 + 后台采样线程。"""

    def __init__(
        self,
        *,
        interval_seconds: float = SAMPLE_INTERVAL_SECONDS,
        window_seconds: int = WINDOW_SECONDS,
    ) -> None:
        self._interval = max(0.5, float(interval_seconds))
        self._window = max(1, int(window_seconds))
        max_points = int(self._window // self._interval) + 1
        self._points: deque[tuple[int, float, float, float]] = deque(maxlen=max(2, max_points))
        self._lock = threading.Lock()
        self._lifecycle_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._last_cpu_usec: int | None = None
        self._last_cpu_mono: float | None = None
        self._fallback_cpu_baseline = False

    # ---- 生命周期 ----
    def start(self) -> None:
        with self._lifecycle_lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop.clear()
            self._last_cpu_usec = _read_cpu_usage_usec()
            self._last_cpu_mono = time.monotonic() if self._last_cpu_usec is not None else None
            self._fallback_cpu_baseline = False
            self._thread = threading.Thread(
                target=self._run,
                name="resource-history",
                daemon=True,
            )
            self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        with self._lifecycle_lock:
            thread = self._thread
            self._thread = None
            self._stop.set()
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=timeout)

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                self.collect_and_record()
            except Exception as exc:  # noqa: BLE001
                logger.debug("resource history sample failed: %s", exc)

    # ---- 采样 ----
    def _consume_cpu_sample(self, usage_usec: int | None, mono: float) -> float | None:
        if usage_usec is None:
            # 非 cgroup 环境回退 psutil: cpu_percent(interval=None) 首次调用只建立
            # 基线、返回值恒为 0.0 无意义; 与 cgroup 分支一致, 首点只建基线不入库。
            if not self._fallback_cpu_baseline:
                self._fallback_cpu_baseline = True
                sample_cpu_percent_fallback()
                return None
            return sample_cpu_percent_fallback()
        last_usec = self._last_cpu_usec
        last_mono = self._last_cpu_mono
        self._last_cpu_usec = usage_usec
        self._last_cpu_mono = mono
        if last_usec is None or last_mono is None:
            return None  # 首个样本只建立基线
        elapsed = mono - last_mono
        delta = usage_usec - last_usec
        if elapsed <= 0 or delta < 0:
            return None
        cores = cpu_quota_cores() or float(os.cpu_count() or 1)
        if cores <= 0:
            return None
        percent = delta / (elapsed * 1_000_000) / cores * 100
        return round(min(100.0, max(0.0, percent)), 2)

    def collect_and_record(self, *, mono: float | None = None, wall: float | None = None) -> bool:
        mono_now = time.monotonic() if mono is None else mono
        wall_now = time.time() if wall is None else wall
        cpu = self._consume_cpu_sample(_read_cpu_usage_usec(), mono_now)
        mem, cache = sample_memory_percent()
        if cpu is None or mem is None:
            return False
        self.record(int(wall_now), cpu, mem, cache)
        return True

    def record(self, ts: int, cpu: float, mem: float, cache: float) -> None:
        point = (
            int(ts),
            round(min(100.0, max(0.0, float(cpu))), 2),
            round(min(100.0, max(0.0, float(mem))), 2),
            round(min(100.0, max(0.0, float(cache))), 2),
        )
        cutoff = point[0] - self._window
        with self._lock:
            while self._points and self._points[0][0] < cutoff:
                self._points.popleft()
            self._points.append(point)

    def latest_cpu_percent(self) -> float | None:
        with self._lock:
            return self._points[-1][1] if self._points else None

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            rows = list(self._points)
        return {
            "window_seconds": self._window,
            "step_seconds": self._interval,
            "t": [row[0] for row in rows],
            "cpu": [row[1] for row in rows],
            "mem": [row[2] for row in rows],
            "cache": [row[3] for row in rows],
        }


resource_history = ResourceHistory()


def start_resource_history() -> None:
    resource_history.start()


def stop_resource_history() -> None:
    resource_history.stop()
