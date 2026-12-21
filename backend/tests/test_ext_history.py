"""维度快照历史归档、历史读取接口与恢复联动。"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
from pathlib import Path
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField, write_ext_parquet
from app.services.ext_history import (
    archive_snapshot,
    list_history_dates,
    load_history_snapshot,
)
from app.services.sector_monitor import SectorMonitorService, _target_key


@pytest.fixture(autouse=True)
def _clear_dim_cache(tmp_path, monkeypatch):
    from app.config import settings
    from app.services import ext_dimension

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    ext_dimension.clear_dimension_cache()
    yield
    ext_dimension.clear_dimension_cache()


def _add_config(
    tmp_path: Path,
    config_id: str,
    field: str,
    *,
    rows: list[dict] | None = None,
    write_current: bool = True,
) -> ExtConfig:
    config = ExtConfig(
        id=config_id,
        label=config_id,
        mode="snapshot",
        fields=[
            ExtField("symbol", "string", "标的代码"),
            ExtField(field, "string", field),
        ],
    )
    ExtConfigStore(tmp_path).upsert(config)
    if write_current and rows is not None:
        cfg_dir = tmp_path / "ext_data" / config_id
        cfg_dir.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(rows).write_parquet(cfg_dir / "part.parquet")
    return config


# ------------------------------------------------------- 归档基础


def test_archive_snapshot_idempotent_and_lists_dates(tmp_path: Path):
    df = pl.DataFrame({
        "symbol": ["600000.SH", "600000.SH", "000001.SZ"],
        "所属概念": ["银行", "金融", "银行"],
    })
    n = archive_snapshot(df, tmp_path, "ext_gn_tdx", "所属概念", dt.date(2026, 12, 1))
    assert n == 2
    archive_snapshot(df, tmp_path, "ext_gn_tdx", "所属概念", dt.date(2026, 12, 2))

    assert list_history_dates(tmp_path, "ext_gn_tdx") == ["2026-12-02", "2026-12-01"]
    loaded = load_history_snapshot(tmp_path, "ext_gn_tdx", "2026-12-01")
    assert loaded is not None
    assert loaded.columns == ["symbol", "所属概念"]
    # 同日覆盖写 (keep last)
    assert loaded.filter(pl.col("symbol") == "600000.SH")["所属概念"].to_list() == ["金融"]
    assert load_history_snapshot(tmp_path, "ext_gn_tdx", "2026-12-03") is None


def test_snapshot_write_archives_only_active_dimension_sources(tmp_path: Path):
    gn_tdx = _add_config(tmp_path, "ext_gn_tdx", "所属概念", write_current=False)
    gn_ths = _add_config(tmp_path, "ext_gn_ths", "所属概念", write_current=False)
    hy_tdx = _add_config(tmp_path, "ext_hy_tdx", "所属行业", write_current=False)

    day = dt.date(2026, 12, 1)
    write_ext_parquet(
        pl.DataFrame({"symbol": ["600000.SH"], "所属概念": ["银行"]}),
        gn_tdx, tmp_path, snapshot_date=day,
    )
    assert (tmp_path / "ext_data/ext_gn_tdx/history/date=2026-12-01/part.parquet").is_file()

    # ext_gn_ths 不是生效概念源 (auto 优先 ext_gn_tdx) → 不归档
    write_ext_parquet(
        pl.DataFrame({"symbol": ["600000.SH"], "所属概念": ["金融"]}),
        gn_ths, tmp_path, snapshot_date=day,
    )
    assert not (tmp_path / "ext_data/ext_gn_ths/history").exists()

    write_ext_parquet(
        pl.DataFrame({"symbol": ["600000.SH"], "所属行业": ["金融-银行"]}),
        hy_tdx, tmp_path, snapshot_date=day,
    )
    assert (tmp_path / "ext_data/ext_hy_tdx/history/date=2026-12-01/part.parquet").is_file()


# ------------------------------------------------------- 历史读取 API


def test_history_and_rows_api_read_snapshot_history(tmp_path: Path):
    from app.api import ext_data as api

    _add_config(
        tmp_path, "ext_gn_tdx", "所属概念",
        rows=[{"symbol": "600000.SH", "所属概念": "最新概念"}],
    )
    hist = tmp_path / "ext_data/ext_gn_tdx/history/date=2026-12-01"
    hist.mkdir(parents=True)
    pl.DataFrame({"symbol": ["600000.SH"], "所属概念": ["历史概念"]}).write_parquet(hist / "part.parquet")

    app = FastAPI()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.include_router(api.router)
    with TestClient(app) as http:
        got = http.get("/api/ext-data/ext_gn_tdx/history")
        assert got.status_code == 200
        assert got.json()["dates"] == ["2026-12-01"]

        latest = http.get("/api/ext-data/ext_gn_tdx/rows?limit=10")
        assert latest.status_code == 200
        assert latest.json()["rows"][0]["所属概念"] == "最新概念"
        assert latest.json()["dates"] == ["2026-12-01"]

        old = http.get("/api/ext-data/ext_gn_tdx/rows?limit=10&date=2026-12-01")
        assert old.status_code == 200
        assert old.json()["date"] == "2026-12-01"
        assert old.json()["rows"][0]["所属概念"] == "历史概念"

        missing = http.get("/api/ext-data/ext_gn_tdx/rows?date=2026-01-02")
        assert missing.status_code == 404

        bad = http.get("/api/ext-data/ext_gn_tdx/rows?date=x/../../../../kline_daily")
        assert bad.status_code == 400


# ------------------------------------------------------- 板块目录签名忽略历史归档


def test_sector_monitor_signature_ignores_history(tmp_path: Path):
    _add_config(
        tmp_path, "ext_gn_tdx", "所属概念",
        rows=[{"symbol": "600000.SH", "所属概念": "人工智能"}],
    )
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_index_instruments=lambda: pl.DataFrame())
    service = SectorMonitorService(repo)
    before = service._data_signature()

    archive_snapshot(
        pl.DataFrame({"symbol": ["600000.SH"], "所属概念": ["人工智能"]}),
        tmp_path, "ext_gn_tdx", "所属概念", dt.date(2026, 12, 1),
    )
    assert service._data_signature() == before


# ------------------------------------------------------- 备份恢复联动


def test_reload_backup_states_migrates_rule_keys_and_refreshes(tmp_path: Path, monkeypatch):
    from app.api.config_backup import reload_backup_states
    from app.services.ext_pull import pull_scheduler

    rule_dir = tmp_path / "user_data" / "monitor_rules"
    rule_dir.mkdir(parents=True)
    old_rule = {
        "id": "r1",
        "name": "旧规则",
        "type": "sector",
        "sector_kind": "concept",
        "sector_targets": [{
            "key": "concept:legacy0000000000",
            "kind": "concept",
            "name": "人工智能",
            "source_id": "ext_gn_ths",
            "field": "所属概念",
            "value": "人工智能",
            "level": None,
        }],
    }
    (rule_dir / "r1.json").write_text(json.dumps(old_rule, ensure_ascii=False), encoding="utf-8")

    captured: dict = {}

    class _Engine:
        def set_rules(self, rules):
            captured["rules"] = rules

    refreshed: list = []
    monkeypatch.setattr(pull_scheduler, "refresh", lambda data_dir: refreshed.append(data_dir))
    cleared: list = []
    monkeypatch.setattr(
        "app.api.ext_data._invalidate_dimension_consumers",
        lambda request: cleared.append(request),
    )

    app_state = SimpleNamespace(
        repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
        monitor_engine=_Engine(),
    )
    request = SimpleNamespace(app=SimpleNamespace(state=app_state))

    reload_backup_states(request, {"monitor_rules": True, "ext_data": True}, preferences_merged=False)

    expected_key = _target_key("concept", "人工智能", None)
    assert captured["rules"][0]["sector_targets"][0]["key"] == expected_key
    saved = json.loads((rule_dir / "r1.json").read_text(encoding="utf-8"))
    assert saved["sector_targets"][0]["key"] == expected_key
    assert refreshed == [tmp_path]
    assert len(cleared) == 1


def test_refresh_after_restore_clears_ext_dimension_caches(tmp_path: Path, monkeypatch):
    from app.api import data_backup as api

    calls: list[str] = []
    monkeypatch.setattr("app.services.ext_dimension.clear_dimension_cache", lambda: calls.append("dim"))
    monkeypatch.setattr("app.services.rps_rotation.invalidate_dimension_cache", lambda: calls.append("rps_dim"))
    monkeypatch.setattr("app.services.rps_rotation.invalidate_cache", lambda: calls.append("rps"))
    monkeypatch.setattr("app.api.overview.invalidate_overview_cache", lambda: calls.append("overview"))
    monkeypatch.setattr("app.factors.relative_strength.clear_caches", lambda: calls.append("rs"))
    monkeypatch.setattr("app.api.data.invalidate_storage_cache", lambda: calls.append("storage"))

    class _Svc:
        def invalidate_catalog(self):
            calls.append("sector")

    app = SimpleNamespace(state=SimpleNamespace(
        repo=SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path)),
        sector_monitor_service=_Svc(),
    ))
    api._refresh_after_restore(app, {"tables": {"ext_data": {}}})
    assert {"dim", "rps_dim", "rps", "overview", "rs", "sector", "storage"} <= set(calls)
