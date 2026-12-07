from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock

import polars as pl
import pytest

from app.config import Settings
from app.market_time import CN_TZ
from app.services import depth_service


def test_startup_heavy_warmup_env_switch():
    with TemporaryDirectory() as d:
        env = Path(d) / ".env"
        env.write_text("STARTUP_HEAVY_WARMUP=false\n", encoding="utf-8")
        settings = Settings(_env_file=env)
    assert settings.startup_heavy_warmup is False


@pytest.mark.parametrize(("latest", "persisted"), [
    (date(2026, 11, 26), True),
    (date(2026, 11, 27), False),
    (None, False),
])
def test_depth_light_startup_only_restores_published_depth(tmp_path, monkeypatch, latest, persisted):
    today = date(2026, 11, 27)
    monkeypatch.setattr(depth_service, "cn_today", lambda: today)
    monkeypatch.setattr(depth_service, "cn_now", lambda: datetime(2026, 11, 27, 16, tzinfo=CN_TZ))
    if persisted:
        out = tmp_path / "depth5" / f"date={latest}" / "part.parquet"
        out.parent.mkdir(parents=True)
        pl.DataFrame({"symbol": ["000001.SZ"], "sealed_up": [True]}).write_parquet(out)
    repo = SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        latest_enriched_date=Mock(return_value=latest),
        get_enriched_latest=Mock(side_effect=AssertionError("cold-cache refresh at startup")),
    )
    svc = depth_service.DepthService()
    svc.set_repo(repo)
    monkeypatch.setattr(svc, "_has_capability", lambda: True)
    finalize = Mock()
    monkeypatch.setattr(svc, "finalize", finalize)

    svc.boot_check(allow_startup_finalize=False)

    repo.latest_enriched_date.assert_called_once_with()
    repo.get_enriched_latest.assert_not_called()
    finalize.assert_not_called()
    assert svc._sealed_date == (latest if persisted else None)
    assert set(svc._sealed_cache) == ({"000001.SZ"} if persisted else set())


def test_depth_default_startup_still_finalizes_same_day_after_close(tmp_path, monkeypatch):
    today = date(2026, 11, 27)
    monkeypatch.setattr(depth_service, "cn_today", lambda: today)
    monkeypatch.setattr(depth_service, "cn_now", lambda: datetime(2026, 11, 27, 16, tzinfo=CN_TZ))
    svc = depth_service.DepthService()
    svc.set_repo(SimpleNamespace(
        store=SimpleNamespace(data_dir=tmp_path),
        get_enriched_latest=lambda: (pl.DataFrame({"symbol": ["000001.SZ"]}), today),
    ))
    monkeypatch.setattr(svc, "_has_capability", lambda: True)
    finalize = Mock()
    monkeypatch.setattr(svc, "finalize", finalize)

    svc.boot_check()

    finalize.assert_called_once_with()
