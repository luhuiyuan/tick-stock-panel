"""任务执行位置判定（本机或远程 worker）。

本机偏好 `local_strategy_backtest_enabled` 关闭时，所有任务统一派发给远程
worker；开启时全部由本机执行。派发目标在创建任务时固定写入 `jobs.dispatch`，
本机与远程 worker 各自领取对应任务，互不抢占。
"""
from __future__ import annotations

from typing import Any

FORMAL_INPUT = "formal_assessment"


def local_strategy_enabled() -> bool:
    from app.services import preferences

    return preferences.get_local_strategy_backtest_enabled()


def dispatch_for_job(kind: str | None = None, config: dict[str, Any] | None = None) -> str:
    """返回任务执行位置：``local`` 或 ``remote``。"""
    del kind, config
    return "local" if local_strategy_enabled() else "remote"
