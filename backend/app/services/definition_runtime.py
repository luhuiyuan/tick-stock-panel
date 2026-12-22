"""定义变更后的运行时刷新单一入口。

信号、因子、策略或资源导入写入后，统一清理表达式/计算/策略缓存并通知监控与
模拟盘状态；API 层只负责校验和持久化，不再各自维护一套失效顺序。
"""
from __future__ import annotations

from pathlib import Path

from fastapi import Request


def _data_dir(request: Request) -> Path:
    repo = getattr(request.app.state, "repo", None)
    store = getattr(repo, "store", None)
    root = getattr(store, "data_dir", None)
    if root is not None:
        return Path(root)
    from app.config import settings

    return Path(settings.data_dir)


def refresh_definition_runtime(request: Request, *, strategies: bool = False) -> None:
    """统一刷新定义相关缓存；策略变更额外同步依赖策略状态的模拟盘。"""
    from app.indicators.pipeline import invalidate_custom_signals
    from app.services import strategy_cache
    from app.strategy import custom_signals

    data_dir = _data_dir(request)
    custom_signals.invalidate_intraday_cache()
    invalidate_custom_signals()
    strategy_cache.clear_cache(data_dir)

    repo = getattr(request.app.state, "repo", None)
    if repo is not None and hasattr(repo, "clear_cache"):
        repo.clear_cache()
    monitor = getattr(request.app.state, "monitor_engine", None)
    if monitor is not None:
        monitor.invalidate_strategy_state()

    if strategies:
        # 策略删除/失效 → 清掉指向它的模拟盘合成评估规则
        from app.strategy import paper_watch

        paper_watch.sync_from_state(request.app.state, data_dir)