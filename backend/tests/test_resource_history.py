"""资源历史曲线采样: CPU 差值换算、内存构成、时间窗口裁剪与接口结构。"""
from __future__ import annotations

import time

from app.services import resource_history as rh
from app.services.resource_history import ResourceHistory


def test_cpu_delta_uses_quota_cores(monkeypatch):
    monkeypatch.setattr(rh, "cpu_quota_cores", lambda: 4.0)
    hist = ResourceHistory(interval_seconds=5, window_seconds=30)

    # 首点只建立基线
    assert hist._consume_cpu_sample(1_000_000, 100.0) is None
    # 1 秒消耗 2 核秒 (2_000_000 usec), 配额 4 核 → 50%
    assert hist._consume_cpu_sample(3_000_000, 101.0) == 50.0
    # 2 秒消耗 12 核秒 → 超配额, 截断到 100%
    assert hist._consume_cpu_sample(15_000_000, 103.0) == 100.0


def test_cpu_delta_ignores_non_positive_elapsed(monkeypatch):
    monkeypatch.setattr(rh, "cpu_quota_cores", lambda: 2.0)
    hist = ResourceHistory()
    hist._consume_cpu_sample(1_000_000, 100.0)
    assert hist._consume_cpu_sample(2_000_000, 100.0) is None


def test_memory_percent_split(monkeypatch):
    monkeypatch.setattr(
        rh,
        "cgroup_memory_breakdown",
        lambda: (4 * 1024**3, 2 * 1024**3, 8 * 1024**3),
    )
    mem, cache = rh.sample_memory_percent()
    assert mem == 50.0
    assert cache == 25.0


def test_record_prunes_points_older_than_window():
    hist = ResourceHistory(interval_seconds=5, window_seconds=30)
    now = int(time.time())
    hist.record(now - 100, 1.0, 50.0, 10.0)
    hist.record(now - 25, 2.0, 51.0, 10.0)
    hist.record(now - 5, 3.0, 52.0, 11.0)
    snap = hist.snapshot()
    assert snap["t"] == [now - 25, now - 5]
    assert snap["cpu"] == [2.0, 3.0]
    assert snap["mem"] == [51.0, 52.0]
    assert snap["cache"] == [10.0, 11.0]
    assert snap["window_seconds"] == 30
    assert snap["step_seconds"] == 5.0


def test_collect_and_record(monkeypatch):
    hist = ResourceHistory(interval_seconds=5, window_seconds=30)
    monkeypatch.setattr(rh, "cpu_quota_cores", lambda: 2.0)
    monkeypatch.setattr(rh, "sample_memory_percent", lambda: (40.0, 5.0))
    monkeypatch.setattr(rh, "_read_cpu_usage_usec", lambda: 1_000_000)
    assert hist.collect_and_record(mono=10.0, wall=1000.0) is False

    monkeypatch.setattr(rh, "_read_cpu_usage_usec", lambda: 3_000_000)
    assert hist.collect_and_record(mono=12.0, wall=1005.0) is True
    snap = hist.snapshot()
    assert snap["t"] == [1005]
    assert snap["cpu"] == [50.0]
    assert snap["mem"] == [40.0]
    assert snap["cache"] == [5.0]
    assert hist.latest_cpu_percent() == 50.0


def test_fallback_cpu_first_sample_only_builds_baseline(monkeypatch):
    """非 cgroup 环境回退 psutil: 首点只建基线 (首调恒 0.0 不入库), 次点起才记录。"""
    monkeypatch.setattr(rh, "_read_cpu_usage_usec", lambda: None)
    calls = []
    monkeypatch.setattr(rh, "sample_cpu_percent_fallback", lambda: calls.append(1) or 12.0)
    monkeypatch.setattr(rh, "sample_memory_percent", lambda: (30.0, 0.0))
    hist = ResourceHistory(interval_seconds=5, window_seconds=30)

    assert hist.collect_and_record(mono=10.0, wall=1000.0) is False
    assert calls == [1]
    assert hist.snapshot()["t"] == []

    assert hist.collect_and_record(mono=15.0, wall=1005.0) is True
    snap = hist.snapshot()
    assert snap["t"] == [1005]
    assert snap["cpu"] == [12.0]
    assert snap["mem"] == [30.0]
    assert calls == [1, 1]


def test_start_stop_is_idempotent(monkeypatch):
    hist = ResourceHistory(interval_seconds=0.5, window_seconds=2)
    monkeypatch.setattr(rh, "_read_cpu_usage_usec", lambda: None)
    monkeypatch.setattr(rh, "sample_cpu_percent_fallback", lambda: 12.0)
    monkeypatch.setattr(rh, "sample_memory_percent", lambda: (30.0, 0.0))
    hist.start()
    first = hist._thread
    hist.start()
    assert hist._thread is first
    # 第 1 个 tick (0.5s) 只建 psutil 基线, 第 2 个 tick (1.0s) 才记录
    time.sleep(1.3)
    hist.stop()
    assert hist._thread is None
    assert len(hist.snapshot()["t"]) >= 1
