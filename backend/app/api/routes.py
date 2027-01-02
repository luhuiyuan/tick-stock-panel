"""API 路由 — Phase 0 仅 /health 与 /api/capabilities。"""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Request

from app import __version__
from app.tickflow import client as tf_client
from app.tickflow.policy import detect_capabilities, tier_label

router = APIRouter()


def _read_cgroup_int(path: Path) -> int | None:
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


def _memory_snapshot() -> dict:
    """内存可观测性 (issue #516): 主进程 RSS + 系统可用 + cgroup v2 节流态。

    让外部看门狗在「服务活着但被 cgroup MemoryHigh 节流到假死」时有数可判,
    而不是只有 status=ok。
    """
    import psutil

    vm = psutil.virtual_memory()
    from app.services.memory_budget import memory_budget

    budget = memory_budget(vm)
    snap: dict[str, object] = {
        "rss_bytes": psutil.Process().memory_info().rss,
        "system_total_bytes": vm.total,
        "system_available_bytes": vm.available,
        "system_used_pct": vm.percent,
        "effective_total_bytes": budget.total_bytes,
        "effective_available_bytes": budget.available_bytes,
    }
    cg = Path("/sys/fs/cgroup")
    if _read_cgroup_int(cg / "memory.current") is not None:
        snap["cgroup_current_bytes"] = _read_cgroup_int(cg / "memory.current")
        snap["cgroup_high_bytes"] = _read_cgroup_int(cg / "memory.high")
        snap["cgroup_max_bytes"] = _read_cgroup_int(cg / "memory.max")
        events: dict[str, int] = {}
        try:
            for line in (cg / "memory.events").read_text(encoding="utf-8").splitlines():
                parts = line.split()
                if len(parts) == 2:
                    try:
                        events[parts[0]] = int(parts[1])
                    except ValueError:
                        continue
        except OSError:
            pass
        if events:
            snap["cgroup_events"] = events
    return snap


@router.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "version": __version__,
        # 三态: none(无key/无效) / free(免费key) / api_key(付费档)
        "mode": tf_client.current_mode(),
        "memory": _memory_snapshot(),
    }


@router.get("/api/system/gc-frames")
def gc_frames(request: Request) -> dict:
    """诊断: 扫描进程内 >50MB 的 polars DataFrame/Series, 报告形状与持有者。

    用于 OOM 排查: cgroup 匿名内存高企时, 先看哪条缓存把宽帧拴在内存里。
    """
    import gc

    import polars as pl

    repo = getattr(request.app.state, "repo", None)
    known: dict[int, str] = {}
    for name in (
        "_enriched_history_cache", "_enriched_cache", "_live_agg_cache",
        "_instruments_cache", "_historical_shares_cache",
    ):
        obj = getattr(repo, name, None)
        if obj is not None and isinstance(obj, pl.DataFrame):
            known[id(obj)] = name
    snap = getattr(repo, "_enriched_history_snapshot", None)
    if isinstance(snap, tuple):
        for part in snap:
            if isinstance(part, pl.DataFrame):
                known[id(part)] = f"_enriched_history_snapshot[{len(known)}]"

    def _attr_chain(obj, depth: int = 4) -> list[str]:
        """从对象出发沿 referrers 回溯到持有它的属性名。"""
        import types

        seen = {id(obj)}
        frontier = [obj]
        chains: list[str] = []
        for _ in range(depth):
            nxt: list = []
            for cur in frontier:
                for ref in gc.get_referrers(cur):
                    if id(ref) in seen:
                        continue
                    seen.add(id(ref))
                    desc = None
                    if isinstance(ref, dict):
                        for key, val in ref.items():
                            try:
                                if val is cur:
                                    desc = f"dict[{key!r}]"
                                    break
                            except TypeError:
                                continue
                        if desc is None:
                            nxt.append(ref)
                    if desc is None:
                        # 实例属性: 在 __dict__ 里找
                        for attr_ref in gc.get_referrers(ref):
                            if isinstance(attr_ref, dict):
                                for key, val in attr_ref.items():
                                    try:
                                        if val is ref:
                                            desc = f"{type(ref).__name__}.{key}"
                                            break
                                    except TypeError:
                                        continue
                                if desc is not None:
                                    break
                    if desc is not None:
                        chains.append(desc)
                    else:
                        nxt.append(ref)
                if len(chains) >= 8:
                    return chains
            frontier = nxt[:200]
            if not frontier:
                break
        return chains

    big: list[dict] = []
    for obj in gc.get_objects():
        if not isinstance(obj, (pl.DataFrame, pl.Series)):
            continue
        try:
            if obj.is_empty():
                continue
            size = obj.estimated_size()
        except Exception:  # noqa: BLE001
            continue
        if size < 50 * 1024 * 1024:
            continue
        big.append({
            "kind": type(obj).__name__,
            "size_mb": round(size / 1048576, 1),
            "shape": list(obj.shape),
            "columns": obj.columns if isinstance(obj, pl.DataFrame) else obj.name,
            "repo_attr": known.get(id(obj)),
            "attr_chain": _attr_chain(obj),
        })
    big.sort(key=lambda item: -item["size_mb"])
    return {"big_frames": big[:20]}


@router.get("/api/system/resources")
def system_resources(request: Request) -> dict:
    """当前服务器资源使用情况 (CPU / 内存 / 磁盘), 前端运行状态展示用。"""
    from app.services.system_resources import system_resources_snapshot

    repo = getattr(request.app.state, "repo", None)
    data_dir = getattr(getattr(repo, "store", None), "data_dir", None)
    return system_resources_snapshot(data_dir, repo=repo)


@router.get("/api/capabilities")
def capabilities() -> dict:
    """前端用来决定哪些功能可用、哪些灰显。"""
    capset = detect_capabilities()
    return {
        "label": tier_label(),
        "capabilities": capset.to_dict(),
    }


@router.post("/api/capabilities/redetect")
def redetect(request: Request) -> dict:
    """用户在设置页"重新检测"按钮。"""
    capset = detect_capabilities(force=True)
    # 同步刷新 app.state 快照 (minute_refresh 等服务的门控读这里) 与财务调度器,
    # 与 settings.py 各探测路径一致 — 否则重检测后服务侧仍读旧 capset 被错误门控
    request.app.state.capabilities = capset
    from app.api.settings import _sync_financial_scheduler_caps
    _sync_financial_scheduler_caps(request.app.state, capset)
    return {
        "label": tier_label(),
        "capabilities": capset.to_dict(),
    }
