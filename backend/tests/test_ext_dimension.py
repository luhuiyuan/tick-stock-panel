"""概念/行业维度数据源优先级: 统一解析、偏好、消费方单表读取与监控 key 迁移。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import polars as pl
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.services import preferences
from app.services.ext_data import ExtConfig, ExtConfigStore, ExtField
from app.services.ext_dimension import (
    describe_dimension_sources,
    list_dimension_candidates,
    resolve_dimension_source,
)
from app.services.sector_monitor import SectorMonitorService, _target_key, migrate_rule_target_keys


@pytest.fixture(autouse=True)
def _tmp_settings(tmp_path, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from app.services import ext_dimension

    ext_dimension.clear_dimension_cache()
    yield tmp_path
    ext_dimension.clear_dimension_cache()


def _add_table(
    tmp_path,
    config_id: str,
    field: str,
    rows: list[dict] | None,
    *,
    label: str | None = None,
    mode: str = "snapshot",
) -> None:
    config = ExtConfig(
        id=config_id,
        label=label or config_id,
        mode=mode,
        fields=[
            ExtField("symbol", "string", "标的代码"),
            ExtField(field, "string", field),
        ],
    )
    ExtConfigStore(tmp_path).upsert(config)
    if rows is not None:
        cfg_dir = tmp_path / "ext_data" / config_id
        cfg_dir.mkdir(parents=True, exist_ok=True)
        pl.DataFrame(rows).write_parquet(cfg_dir / "part.parquet")


def _concept_rows(mapping: dict[str, str]) -> list[dict]:
    return [{"symbol": sym, "所属概念": val} for sym, val in mapping.items()]


def _industry_rows(mapping: dict[str, str]) -> list[dict]:
    return [{"symbol": sym, "所属行业": val} for sym, val in mapping.items()]


# ------------------------------------------------------- 解析优先级


def test_auto_prefers_qatdx_presets(tmp_path):
    _add_table(tmp_path, "ext_gn_tdx", "所属概念", _concept_rows({"600000.SH": "通达信概念"}))
    _add_table(tmp_path, "ext_gn_ths", "所属概念", _concept_rows({"600000.SH": "同花顺概念"}))
    _add_table(tmp_path, "ext_hy_tdx", "所属行业", _industry_rows({"600000.SH": "金融-银行"}))
    _add_table(tmp_path, "ext_hy_ths", "所属同花顺行业", _industry_rows({"600000.SH": "银行-银行"}))

    concept = resolve_dimension_source(tmp_path, "concept")
    industry = resolve_dimension_source(tmp_path, "industry")
    assert concept is not None and concept.config.id == "ext_gn_tdx"
    assert concept.field == "所属概念" and concept.reason == "auto" and concept.has_data
    assert industry is not None and industry.config.id == "ext_hy_tdx"
    assert industry.field == "所属行业"


def test_auto_falls_back_when_qatdx_has_no_data(tmp_path):
    _add_table(tmp_path, "ext_gn_tdx", "所属概念", None)  # 只有配置, 无 parquet
    _add_table(tmp_path, "ext_gn_ths", "所属概念", _concept_rows({"600000.SH": "银行"}))

    source = resolve_dimension_source(tmp_path, "concept")
    assert source is not None and source.config.id == "ext_gn_ths" and source.has_data


def test_auto_without_any_data_returns_first_preset(tmp_path):
    _add_table(tmp_path, "ext_gn_ths", "所属概念", None)
    _add_table(tmp_path, "ext_gn_tdx", "所属概念", None)

    source = resolve_dimension_source(tmp_path, "concept")
    assert source is not None and source.config.id == "ext_gn_tdx" and not source.has_data


def test_explicit_selection_wins_even_without_data(tmp_path):
    _add_table(tmp_path, "ext_gn_tdx", "所属概念", _concept_rows({"600000.SH": "通达信概念"}))
    _add_table(tmp_path, "ext_gn_ths", "所属概念", _concept_rows({"600000.SH": "同花顺概念"}))
    _add_table(tmp_path, "ext_gn_empty", "所属概念", None)

    preferences.set_ext_dimension_source("concept", "ext_gn_ths")
    source = resolve_dimension_source(tmp_path, "concept")
    assert source is not None and source.config.id == "ext_gn_ths"
    assert source.reason == "explicit"

    # 显式指定无数据表: 保持空数据, 不悄悄回退到有数据的表
    preferences.set_ext_dimension_source("concept", "ext_gn_empty")
    source = resolve_dimension_source(tmp_path, "concept")
    assert source is not None and source.config.id == "ext_gn_empty"
    assert source.reason == "explicit" and source.has_data is False

    desc = describe_dimension_sources(tmp_path)["concept"]
    assert desc["resolved"]["id"] == "ext_gn_empty"
    assert desc["warning"] and "暂无数据" in desc["warning"]


def test_invalid_explicit_falls_back_to_auto(tmp_path):
    _add_table(tmp_path, "ext_gn_tdx", "所属概念", _concept_rows({"600000.SH": "通达信概念"}))
    _add_table(tmp_path, "ext_hy_ths", "所属同花顺行业", _industry_rows({"600000.SH": "银行-银行"}))

    preferences.set_ext_dimension_source("concept", "missing_table")
    source = resolve_dimension_source(tmp_path, "concept")
    assert source is not None and source.config.id == "ext_gn_tdx" and source.reason == "auto"
    desc = describe_dimension_sources(tmp_path)["concept"]
    assert desc["warning"] and "不可用" in desc["warning"]

    # 指向只有行业字段的表 → 同样视为不可用回退 auto
    preferences.set_ext_dimension_source("concept", "ext_hy_ths")
    source = resolve_dimension_source(tmp_path, "concept")
    assert source is not None and source.config.id == "ext_gn_tdx"


def test_custom_table_used_when_no_presets_exist(tmp_path):
    _add_table(tmp_path, "my_concept", "所属概念", _concept_rows({"600000.SH": "自定义概念"}))
    source = resolve_dimension_source(tmp_path, "concept")
    assert source is not None and source.config.id == "my_concept" and source.has_data
    candidates = list_dimension_candidates(tmp_path, "concept")
    assert [c["id"] for c in candidates] == ["my_concept"]


def test_no_tables_returns_none(tmp_path):
    assert resolve_dimension_source(tmp_path, "concept") is None
    assert resolve_dimension_source(tmp_path, "industry") is None


# ------------------------------------------------------- 消费方只读一张表


def test_rps_map_reads_only_active_source(tmp_path):
    from app.services import rps_rotation

    rps_rotation.invalidate_dimension_cache()
    _add_table(tmp_path, "ext_gn_tdx", "所属概念", _concept_rows({"600000.SH": "人工智能"}))
    _add_table(tmp_path, "ext_gn_ths", "所属概念", _concept_rows({"600000.SH": "芯片", "000001.SZ": "银行"}))

    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    map_df, count = rps_rotation._load_concept_map_df(repo, "concept")
    assert count == 1  # 只读 ext_gn_tdx, 不合并 ext_gn_ths
    assert set(map_df["concept"].to_list()) == {"人工智能"}

    preferences.set_ext_dimension_source("concept", "ext_gn_ths")
    rps_rotation.invalidate_dimension_cache()
    map_df, count = rps_rotation._load_concept_map_df(repo, "concept")
    assert count == 2
    assert set(map_df["concept"].to_list()) == {"芯片", "银行"}


def test_overview_dimension_rank_reads_only_active_source(tmp_path):
    from app.services.market_overview_builder import _dimension_rank

    _add_table(tmp_path, "ext_gn_tdx", "所属概念", _concept_rows({"600000.SH": "人工智能"}))
    _add_table(tmp_path, "ext_gn_ths", "所属概念", _concept_rows({"600000.SH": "芯片"}))
    rows = [{"symbol": "600000.SH", "name": "浦发", "change_pct": 0.01, "amount": 1e8}]
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))

    result = _dimension_rank(rows, repo, "concept")
    names = {item["name"] for item in result["leading"]}
    assert names == {"人工智能"}


def test_sector_monitor_targets_single_source_and_stable_key(tmp_path):
    _add_table(tmp_path, "ext_gn_tdx", "所属概念", _concept_rows({"600000.SH": "人工智能"}))
    _add_table(tmp_path, "ext_gn_ths", "所属概念", _concept_rows({"600000.SH": "人工智能", "000001.SZ": "芯片"}))
    repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path), get_index_instruments=lambda: pl.DataFrame())

    service = SectorMonitorService(repo)
    targets = service.list_targets()["concept"]
    names = [t["name"] for t in targets]
    assert names == ["人工智能"]
    key_before = targets[0]["key"]
    assert key_before == _target_key("concept", "人工智能", None)

    # 切换数据源后目标集合随新表变化, 但同名概念的 key 保持不变 (已配置规则不失效)
    preferences.set_ext_dimension_source("concept", "ext_gn_ths")
    service.invalidate_catalog()
    switched = {t["name"]: t for t in service.list_targets()["concept"]}
    assert set(switched) == {"人工智能", "芯片"}
    assert switched["人工智能"]["key"] == key_before
    assert switched["人工智能"]["source_id"] == "ext_gn_ths"


def test_migrate_rule_target_keys_is_idempotent():
    old_key = "concept:0123456789abcdef"
    rule = {
        "id": "r1",
        "type": "sector",
        "sector_kind": "concept",
        "sector_targets": [{
            "key": old_key, "kind": "concept", "name": "人工智能",
            "source_id": "ext_gn_ths", "field": "所属概念",
            "value": "人工智能", "level": None,
        }],
    }
    rules, changed = migrate_rule_target_keys([rule])
    new_key = _target_key("concept", "人工智能", None)
    assert changed == ["r1"]
    assert rules[0]["sector_targets"][0]["key"] == new_key
    assert rules[0]["sector_targets"][0]["name"] == "人工智能"

    again, changed_again = migrate_rule_target_keys(rules)
    assert changed_again == []
    assert again[0]["sector_targets"][0]["key"] == new_key

    # 缺 value 的极老目标保持原样 (后续由 missing_target_keys 提示重选)
    legacy = {"id": "r2", "type": "sector", "sector_targets": [{"key": old_key, "kind": "concept", "name": "旧概念"}]}
    rules2, changed2 = migrate_rule_target_keys([legacy])
    assert changed2 == [] and rules2[0]["sector_targets"][0]["key"] == old_key


# ------------------------------------------------------- 监控字段默认值


def test_monitor_ext_fields_follow_active_source(tmp_path):
    _add_table(tmp_path, "ext_gn_tdx", "所属概念", _concept_rows({"600000.SH": "人工智能"}))
    _add_table(tmp_path, "ext_hy_tdx", "所属行业", _industry_rows({"600000.SH": "金融-银行"}))

    fields = preferences.get_monitor_ext_fields()
    assert fields["concept"]["field"] == "ext_gn_tdx.所属概念"
    assert fields["industry"]["field"] == "ext_hy_tdx.所属行业"

    # 旧版默认值 (同花顺字段) 视为未自定义, 跟随生效数据源
    preferences.save({"monitor_ext_fields": {
        "concept": {"field": "ext_gn_ths.所属概念"},
        "industry": {"field": "ext_hy_ths.所属同花顺行业"},
    }})
    fields = preferences.get_monitor_ext_fields()
    assert fields["concept"]["field"] == "ext_gn_tdx.所属概念"
    assert fields["industry"]["field"] == "ext_hy_tdx.所属行业"

    # 用户自定义字段保留
    preferences.save({"monitor_ext_fields": {
        "concept": {"field": "my_tbl.题材", "maxTags": 3},
        "industry": None,
    }})
    fields = preferences.get_monitor_ext_fields()
    assert fields["concept"]["field"] == "my_tbl.题材"
    assert fields["concept"]["maxTags"] == 3
    assert fields["industry"]["field"] == "ext_hy_tdx.所属行业"


# ------------------------------------------------------- 行业归档跟随生效表


def test_industry_archive_follows_active_source(tmp_path):
    from app.factors import relative_strength as rs
    from app.services.ext_data import write_ext_parquet

    config = ExtConfig(
        id="ext_hy_tdx", label="扩展行业 (通达信)", mode="snapshot",
        fields=[ExtField("symbol", "string", "代码"), ExtField("所属行业", "string", "所属行业")],
    )
    ExtConfigStore(tmp_path).upsert(config)
    df = pl.DataFrame({"symbol": ["600000.SH"], "所属行业": ["金融-银行"]})
    write_ext_parquet(df, config, tmp_path, snapshot_date=__import__("datetime").date(2026, 12, 1))
    rs.clear_caches()

    part = tmp_path / "ext_data" / "ext_hy_tdx" / "history" / "date=2026-12-01" / "part.parquet"
    assert part.exists()
    archive = rs.load_industry_archive(tmp_path)
    assert archive is not None
    assert set(archive["industry"].to_list()) == {"银行"}
    assert __import__("datetime").date(2026, 12, 1) in archive["as_of"].to_list()


# ------------------------------------------------------- API


def test_dimension_sources_api_get_and_put(tmp_path, monkeypatch):
    from app.api import ext_data as api

    monkeypatch.setattr("app.services.auth.is_configured", lambda: False)
    monkeypatch.setattr("app.api.auth._is_local_setup", lambda _request: True)
    _add_table(tmp_path, "ext_gn_tdx", "所属概念", _concept_rows({"600000.SH": "人工智能"}))
    _add_table(tmp_path, "ext_gn_ths", "所属概念", _concept_rows({"600000.SH": "芯片"}))
    _add_table(tmp_path, "ext_hy_tdx", "所属行业", _industry_rows({"600000.SH": "金融-银行"}))

    app = FastAPI()
    app.state.repo = SimpleNamespace(store=SimpleNamespace(data_dir=tmp_path))
    app.include_router(api.router)
    with TestClient(app) as http:
        got = http.get("/api/ext-data/dimension-sources")
        assert got.status_code == 200
        data = got.json()
        assert data["concept"]["resolved"]["id"] == "ext_gn_tdx"
        assert data["concept"]["selected"] == "auto"
        assert {c["id"] for c in data["concept"]["candidates"]} == {"ext_gn_tdx", "ext_gn_ths"}

        put = http.put("/api/ext-data/dimension-sources", json={"kind": "concept", "config_id": "ext_gn_ths"})
        assert put.status_code == 200
        assert put.json()["concept"]["selected"] == "ext_gn_ths"
        assert put.json()["concept"]["resolved"]["id"] == "ext_gn_ths"
        assert put.json()["concept"]["resolved"]["reason"] == "explicit"

        auto = http.put("/api/ext-data/dimension-sources", json={"kind": "concept", "config_id": "auto"})
        assert auto.status_code == 200 and auto.json()["concept"]["selected"] == "auto"

        missing = http.put("/api/ext-data/dimension-sources", json={"kind": "concept", "config_id": "nope"})
        assert missing.status_code == 404

        wrong_field = http.put("/api/ext-data/dimension-sources", json={"kind": "concept", "config_id": "ext_hy_tdx"})
        assert wrong_field.status_code == 400

        bad_kind = http.put("/api/ext-data/dimension-sources", json={"kind": "theme", "config_id": "auto"})
        assert bad_kind.status_code == 422
