from __future__ import annotations

import logging

from fastapi import FastAPI

from app.bootstrap.lifespan import _bootstrap_storage_and_seeds
from app.services import worker_runtime


def test_worker_mode_does_not_block_startup_on_enriched_refresh(tmp_path, monkeypatch):
    """回归: worker 模式同步预热 100 万行会超过桌面端 60s 启动等待。"""
    worker_runtime.save_runtime_config(
        mode="worker", cloud_url="https://example.com", data_dir=tmp_path,
    )

    calls = []
    repo = type("Repo", (), {})()
    repo.refresh_cache = lambda **kwargs: calls.append(kwargs)
    app = FastAPI()
    app.state.mining_lock_acquired = False

    import app.factors.store as factors_store
    import app.plugins.qatdx.archive_cache as archive_cache
    import app.services.auth as auth
    import app.services.limit_up_research as limit_up_research
    import app.services.mining_jobs as mining_jobs
    import app.services.mining_manager as mining_manager
    import app.services.rise_research as rise_research
    import app.services.trading_day as trading_day

    monkeypatch.setattr(auth, "bootstrap_from_env", lambda: None)
    monkeypatch.setattr(archive_cache, "configure_cache", lambda *_: None)
    monkeypatch.setattr(limit_up_research, "load_saved_limit_up_research", lambda *_: None)
    monkeypatch.setattr(rise_research, "load_saved_rise_research", lambda *_: None)
    monkeypatch.setattr(trading_day, "set_calendar_store", lambda *_: None)
    monkeypatch.setattr(factors_store, "load_runtime_registry", lambda *_: [])
    monkeypatch.setattr(
        mining_manager, "MiningJobManager",
        lambda *a, **k: type("Manager", (), {"recover_interrupted": lambda self: 0})(),
    )
    monkeypatch.setattr(mining_jobs, "MiningRunStore", lambda *a, **k: None)

    store = type("Store", (), {"data_dir": tmp_path})()

    _bootstrap_storage_and_seeds(
        app,
        data_store_cls=lambda: store,
        repository_cls=lambda s: repo,
        log=logging.getLogger("test"),
    )

    assert calls == [{"background": True, "warm_enriched": True}]