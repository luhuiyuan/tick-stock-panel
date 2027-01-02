"""本机研究基准的磁盘索引与就绪逻辑。

基准本体是内容寻址的 parquet，但进程重启后内存状态会清空。这里把最近一次
成功构建的窗口、日线版本与基准元数据写进 ``local-current.json``：重启时只要
窗口、最新日线日期、限价策略与除权文件都没变，就直接加载已有 parquet，
不再重新扫描全部分区并重写一份同名文件。
"""
from __future__ import annotations

import json
import logging
import threading
from pathlib import Path

log = logging.getLogger(__name__)

INDEX_NAME = "local-current.json"
INDEX_FORMAT = "tsp.performance.local-current.v1"
_FALLBACK_LOCK = threading.Lock()


def baseline_key(start: str | None, end: str | None, latest_daily_date) -> tuple:
    """进程内判断基准是否需要重建的键；与旧实现保持同一语义。"""
    return (start, end, str(latest_daily_date))


def index_path(data_dir: Path) -> Path:
    return Path(data_dir) / "backtest_jobs" / "research_baselines" / INDEX_NAME


def _state_lock(app_state) -> threading.Lock:
    lock = getattr(app_state, "performance_baseline_lock", None)
    if lock is None:
        lock = _FALLBACK_LOCK
        try:
            app_state.performance_baseline_lock = lock
        except Exception:  # noqa: BLE001 — 测试里的只读 state 可退回模块锁
            pass
    return lock


def save_local_baseline_index(
    data_dir: Path,
    baseline,
    report: dict,
    *,
    start: str | None,
    end: str | None,
    latest_daily_date,
) -> None:
    """原子写入当前基准索引；写失败只记日志，不影响本次初检。"""
    from app.services.performance_queue import dependency_digest

    path = index_path(data_dir)
    payload = {
        "format": INDEX_FORMAT,
        "start": start,
        "end": end,
        "latest_daily_date": str(latest_daily_date or ""),
        "artifact": baseline.facts,
        "sha256": baseline.sha256,
        "provenance": baseline.provenance,
        "calendar": list(baseline.calendar),
        "assessment": baseline.assessment,
        "scan": baseline.scan,
        "local": bool(baseline.local),
        "local_limit_policy": baseline.local_limit_policy,
        "local_limit_rights_sha256": baseline.local_limit_rights_sha256,
        "version": baseline.snapshot()[0],
        "report": report,
    }
    temporary = path.with_name(f".{path.name}.tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps(payload, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        temporary.replace(path)
    except Exception as exc:  # noqa: BLE001
        log.warning("本机研究基准索引写入失败: %s", exc)
        temporary.unlink(missing_ok=True)


def load_local_baseline_index(
    data_dir: Path,
    *,
    start: str | None,
    end: str | None,
    latest_daily_date,
):
    """按当前窗口与日线版本加载已冻结的本机基准；任何校验不通过都返回 None。"""
    from app.services.local_signal_limits import POLICY
    from app.services.performance_queue import dependency_digest
    from app.services.performance_signals import FrozenSignalBaseline
    from app.services.xdxr_ref import path_for as rights_path_for

    path = index_path(data_dir)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict) or payload.get("format") != INDEX_FORMAT:
        return None
    if (payload.get("start") != start or payload.get("end") != end
            or payload.get("latest_daily_date") != str(latest_daily_date or "")):
        return None
    if payload.get("local_limit_policy") != POLICY:
        return None
    rights_path = rights_path_for(data_dir)
    current_rights = dependency_digest(rights_path) if rights_path.is_file() else None
    if payload.get("local_limit_rights_sha256") != current_rights:
        return None
    artifact = payload.get("artifact")
    if not isinstance(artifact, str) or not artifact:
        return None
    relative = Path(artifact)
    if relative.is_absolute():
        return None
    root = Path(data_dir).resolve()
    full = (root / relative).resolve()
    if not full.is_relative_to(root) or not full.is_file():
        return None
    try:
        if dependency_digest(full) != payload.get("sha256"):
            return None
        baseline = FrozenSignalBaseline(
            artifact,
            payload["sha256"],
            payload["provenance"],
            tuple(payload["calendar"]),
            payload["assessment"],
            payload["scan"],
            local=bool(payload.get("local")),
            local_limit_policy=payload.get("local_limit_policy"),
            local_limit_rights_sha256=payload.get("local_limit_rights_sha256"),
        )
        version, _ = baseline.snapshot()
    except Exception:  # noqa: BLE001 — 索引损坏时回退重建
        return None
    if version != payload.get("version"):
        return None
    report = payload.get("report")
    if not isinstance(report, dict):
        return None
    return baseline, report


def sync_signal_baseline_preference(baseline) -> None:
    """把当前生效的基准版本同步到偏好，供信号目录的版本指纹使用。

    目录指纹依赖这份偏好；若只在手动初检时写入，重启后或基准换版后偏好可能
    仍是旧值，导致所有信号被登记成另一批无证据的新版本，已完成初检不再显示。
    """
    from app.services import preferences

    try:
        version = baseline.snapshot()[0]
    except Exception:  # noqa: BLE001 — 快照校验失败不应阻断列表或预热
        return
    if preferences.get_performance_signal_baseline() != version:
        try:
            preferences.set_performance_signal_baseline(version)
        except Exception:  # noqa: BLE001 — 写盘失败仅影响本次同步，下次重试
            log.warning("信号基准版本偏好同步失败", exc_info=True)


def _install_local_baseline(app, baseline, report, key) -> None:
    app.state.performance_baseline = baseline
    app.state.performance_baseline_key = key
    app.state.performance_baseline_report = report
    app.state.verified_signal_baseline = baseline
    sync_signal_baseline_preference(baseline)


def ensure_performance_baseline(app, *, build_timeout: float = 1.0):
    """确保 ``app.state.verified_signal_baseline`` 可用。

    顺序：正式基准优先 → 当前内存命中 → 磁盘索引复用 → 现场构建并写索引。
    多个入口（启动预热线程、回测 owner 对账、接口按需补建）通过同一把锁串行，
    避免重复构建同一份基准。
    """
    from app.services import preferences
    from app.services.heavy_job_limiter import HeavyJobLimitTimeoutError, shared_heavy_job_limiter
    from app.services.local_performance_baseline import build_local_baseline_with_report

    state = app.state
    data_dir = state.repo.store.data_dir
    start, end = preferences.get_performance_baseline_range()
    latest = state.repo.latest_daily_date()
    key = baseline_key(start, end, latest)
    lock = _state_lock(state)
    with lock:
        formal_release = getattr(state, "formal_baseline_release", None)
        if formal_release is not None:
            try:
                formal = formal_release.refresh()
            except Exception as exc:  # noqa: BLE001 — 正式基准异常时继续用本机研究基准
                log.warning("正式历史基准加载失败: %s", exc)
                formal = None
            state.formal_baseline_rejected = bool(getattr(formal_release, "rejected", False))
            if formal is not None:
                state.verified_signal_baseline = formal
                sync_signal_baseline_preference(formal)
                return formal
        current = getattr(state, "verified_signal_baseline", None)
        if current is not None and not current.local:
            return current
        if (current is not None and getattr(state, "performance_baseline_key", None) == key):
            sync_signal_baseline_preference(current)
            return current

        loaded = load_local_baseline_index(
            data_dir, start=start, end=end, latest_daily_date=latest)
        if loaded is not None:
            baseline, report = loaded
            _install_local_baseline(app, baseline, report, key)
            log.info("本机研究基准复用: %s ~ %s, %s 个交易日, 有价覆盖 %s",
                     report.get("start"), report.get("end"), report.get("days"),
                     report.get("coverage"))
            return baseline

        try:
            with shared_heavy_job_limiter.slot("normal", timeout=build_timeout):
                built, report = build_local_baseline_with_report(
                    data_dir, start=start, end=end)
        except HeavyJobLimitTimeoutError:
            state.performance_baseline_report = {
                **(getattr(state, "performance_baseline_report", None) or {}),
                "reason": "busy",
            }
            return None
        except Exception as exc:  # noqa: BLE001 — 数据变化时下轮重试，不拖垮队列
            log.warning("本机研究基准构建失败: %s", exc)
            state.performance_baseline_report = {
                **(getattr(state, "performance_baseline_report", None) or {}),
                "reason": "build_failed",
            }
            return None
        state.performance_baseline = built
        state.performance_baseline_key = key
        state.performance_baseline_report = report
        if built is not None:
            state.verified_signal_baseline = built
            sync_signal_baseline_preference(built)
            save_local_baseline_index(
                data_dir, built, report, start=start, end=end, latest_daily_date=latest)
            log.info("本机研究基准就绪: %s ~ %s, %s 个交易日, 有价覆盖 %s",
                     report.get("start"), report.get("end"), report.get("days"),
                     report.get("coverage"))
        else:
            state.verified_signal_baseline = None
            log.warning("本机研究基准不可用: %s (%s ~ %s)",
                        report.get("reason"), start, end)
        return built


def start_baseline_warmup(app, *, interval: float = 3.0, wait_timeout: float = 120.0) -> None:
    """启动阶段异步预热基准，不依赖回测 owner 线程是否拿到锁。

    启动时数据完整性修复/矩阵预热等任务会占用重任务槽位。这里先排队等待槽位
    （不持有基准状态锁），拿到后再进入构建；等待期间接口按需补建不会互相阻塞。
    启动即入队也能让基准排在 30 秒后才触发的完整性修复之前，避免被长时间饿死。
    """
    from app.services.heavy_job_limiter import HeavyJobLimitTimeoutError, shared_heavy_job_limiter

    stop = threading.Event()
    app.state.performance_baseline_stop = stop

    def _run() -> None:
        while not stop.is_set():
            try:
                with shared_heavy_job_limiter.slot("normal", timeout=wait_timeout):
                    if ensure_performance_baseline(app, build_timeout=0.1) is not None:
                        return
            except HeavyJobLimitTimeoutError:
                log.warning("本机研究基准等待重任务槽位超时，继续重试")
            except Exception:  # noqa: BLE001 — 预热失败留给 owner 对账继续重试
                log.exception("本机研究基准预热失败")
            stop.wait(interval)

    thread = threading.Thread(
        target=_run, name="performance-baseline-warmup", daemon=True)
    app.state.performance_baseline_warmup = thread
    thread.start()
