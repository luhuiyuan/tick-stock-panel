from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _default_local_execution(monkeypatch: pytest.MonkeyPatch):
    """测试默认本机执行，避免受运行目录里真实偏好文件影响；远程用例自行覆盖。"""
    from app.services import remote_dispatch

    monkeypatch.setattr(remote_dispatch, "local_strategy_enabled", lambda: True)
