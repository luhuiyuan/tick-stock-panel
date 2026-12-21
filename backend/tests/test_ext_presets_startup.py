"""内置概念/行业 preset 启动契约。

出厂即带【完整可用的拉取配方】(URL / 鉴权 / 两级请求 fanout), 不是空壳 —
「数据」页展开表 → 拉取 就能看到一份真实可跑的配方, 供接入自有源照抄。

ensure_builtin_presets 的契约:
  - 只创建/补齐 config.json, 不拉取数据 (数据由调度器或用户手动触发)
  - 创建仅发生在首次安装 (播种标记缺失); 已播种后删除的内置表不复活
  - 空壳 / 历代出厂配方 → 补齐/替换为当前配方 (不受播种标记限制)
  - 用户自定义过 pull (URL 非出厂值) 或 description → 一律不碰
  - 失败只记 warning, 不阻断启动
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from app.services.ext_data import ExtConfigStore, PullConfig
from app.services.ext_presets import (
    _RETIRED_FACTORY_PULLS,
    _concept_preset,
    _industry_preset,
    _tdx_concept_preset,
    _tdx_industry_preset,
    ensure_builtin_presets,
)

_PRESET_IDS = ("ext_gn_ths", "ext_hy_ths")


def test_builtin_presets_ship_with_complete_pull() -> None:
    """出厂 preset 自带完整拉取配方: URL / 鉴权 / 两级请求一应俱全。"""
    for preset in (_concept_preset(), _industry_preset()):
        pull = preset.pull
        assert pull is not None, f"{preset.id} 出厂未带拉取配方"
        assert pull.url.startswith("https://"), f"{preset.id} 缺少第一级 URL"
        assert pull.response_path, f"{preset.id} 缺少响应路径"
        assert pull.auth and pull.auth.get("type") == "header", f"{preset.id} 缺少鉴权配置"
        # 凭据复用 fuyao 行情插件, 用户只需在一处填 Key
        assert pull.auth.get("key_ref") == "fuyao_api_key", f"{preset.id} 未复用 fuyao 凭据"

        fanout = pull.fanout
        assert fanout, f"{preset.id} 缺少两级拉取配方"
        assert fanout["url"].startswith("https://"), f"{preset.id} fanout 缺少第二级 URL"
        for key in ("param", "id_field", "member_id_field",
                    "symbol_col", "name_col", "value_col"):
            assert fanout.get(key), f"{preset.id} fanout 缺少 {key}"
        assert fanout.get("separator"), f"{preset.id} fanout 缺少拼接符"


def test_ensure_builtin_presets_writes_complete_configs(tmp_path: Path) -> None:
    """全新数据目录: 启动即落完整配方, 两张表都带 fanout。"""
    asyncio.run(ensure_builtin_presets(tmp_path))

    store = ExtConfigStore(tmp_path)
    for cid in _PRESET_IDS:
        config = store.get(cid)
        assert config is not None, f"{cid} 配置未创建"
        assert config.pull is not None, f"{cid} 出厂配方未写入"
        assert config.pull.url, f"{cid} 第一级 URL 为空"
        assert config.pull.fanout, f"{cid} 两级配方未写入"


# ------------------------------------------------------- 只播种一次 (不复活)
def test_seed_marker_written_on_first_install_and_survives_delete(tmp_path: Path) -> None:
    """首次安装写播种标记; 标记在 ext_data 根下, 删除单表目录不会误清。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    marker = tmp_path / "ext_data" / ".builtin_presets_seeded"
    assert marker.exists(), "首次安装未写播种标记"

    assert ExtConfigStore(tmp_path).delete("ext_gn_ths") is True
    assert marker.exists(), "删除单表误清了播种标记"


def test_deleted_builtin_preset_is_not_resurrected(tmp_path: Path) -> None:
    """已播种后删除内置表 → 重启不复活 (用户可能已接自有概念/行业源)。

    复活会让两套表并存, 内置表每天再拉 710 次成分股调用。
    """
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)
    assert store.delete("ext_gn_ths") is True

    asyncio.run(ensure_builtin_presets(tmp_path))

    assert store.get("ext_gn_ths") is None, "已播种后被删除的内置表又被复活"
    assert store.get("ext_hy_ths") is not None, "存活的另一张表不应受影响"


def test_partial_install_fills_missing_once_then_stops(tmp_path: Path) -> None:
    """老库升级形态: 目录里已有部分预设但无标记 → 补齐缺失 + 落标记 (仅此一次)。"""
    store = ExtConfigStore(tmp_path)
    store.upsert(_industry_preset())

    asyncio.run(ensure_builtin_presets(tmp_path))

    refreshed = ExtConfigStore(tmp_path)
    assert refreshed.get("ext_gn_ths") is not None, "缺的预设未被补齐"
    assert refreshed.delete("ext_gn_ths") is True
    asyncio.run(ensure_builtin_presets(tmp_path))
    assert refreshed.get("ext_gn_ths") is None, "播种后再次删除仍被复活"


def test_ensure_builtin_presets_fills_empty_shell(tmp_path: Path) -> None:
    """空壳配置 (无 pull, #199 之后的形态) → 补齐为完整配方。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)
    config = store.get("ext_gn_ths")
    assert config is not None
    config.pull = None
    store.upsert(config)

    asyncio.run(ensure_builtin_presets(tmp_path))

    refreshed = ExtConfigStore(tmp_path).get("ext_gn_ths")
    assert refreshed is not None and refreshed.pull is not None
    assert refreshed.pull.fanout, "空壳配置未被补齐为完整配方"


def test_ensure_builtin_presets_keeps_custom_user_pull(tmp_path: Path) -> None:
    """用户自定义过 pull (URL 不等于历代出厂值) → 一律不动, 即使 enabled=True。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)
    config = store.get("ext_gn_ths")
    assert config is not None

    config.pull = PullConfig(
        url="https://example.com/my-own-concepts", enabled=True
    )
    store.upsert(config)

    asyncio.run(ensure_builtin_presets(tmp_path))

    refreshed = ExtConfigStore(tmp_path).get("ext_gn_ths")
    assert refreshed is not None and refreshed.pull is not None
    assert refreshed.pull.url == "https://example.com/my-own-concepts"
    assert refreshed.pull.enabled is True, "自定义拉取配置被静默改写, 违反「绝不覆盖」原则"


def test_ensure_builtin_presets_replaces_retired_factory_pulls(tmp_path: Path) -> None:
    """pull.url 命中历代废弃出厂值 → 替换为带 fanout 的当前配方。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)

    for cid in _PRESET_IDS:
        config = store.get(cid)
        assert config is not None
        for retired in _RETIRED_FACTORY_PULLS[cid]:
            config.pull = PullConfig(url=retired["url"], enabled=True)
            store.upsert(config)

            asyncio.run(ensure_builtin_presets(tmp_path))

            refreshed = ExtConfigStore(tmp_path).get(cid)
            assert refreshed is not None and refreshed.pull is not None
            assert refreshed.pull.fanout, (
                f"{cid} 旧出厂配方 {retired['url']} 未替换为带 fanout 的当前配方"
            )


def test_ensure_builtin_presets_syncs_retired_factory_description(tmp_path: Path) -> None:
    """description 命中出厂前缀 → 同步为当前文案; 用户自定义描述不动。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)

    config = store.get("ext_gn_ths")
    assert config is not None
    old_factory_desc = "同花顺概念分类 (首次启动自动拉取, 可在扩展数据页手动更新)"
    config.description = old_factory_desc
    store.upsert(config)

    asyncio.run(ensure_builtin_presets(tmp_path))

    refreshed = ExtConfigStore(tmp_path).get("ext_gn_ths")
    assert refreshed is not None
    assert refreshed.description == _concept_preset().description, "旧出厂文案未同步"

    # 用户自定义描述 (非出厂前缀) → 不动
    refreshed.description = "我自己的概念表, 别动"
    store.upsert(refreshed)
    asyncio.run(ensure_builtin_presets(tmp_path))
    final = ExtConfigStore(tmp_path).get("ext_gn_ths")
    assert final is not None
    assert final.description == "我自己的概念表, 别动"


# ------------------------------------------------------- QAtdx 通达信概念预设
def test_tdx_concept_preset_uses_qatdx_collector() -> None:
    """ext_gn_tdx 走 QAtdx 板块采集器, 字段结构与同花顺概念表一致。"""
    preset = _tdx_concept_preset()
    assert preset.id == "ext_gn_tdx"
    assert preset.mode == "snapshot"
    assert preset.pull is not None
    assert preset.pull.collector == "qatdx.blocks"
    assert (preset.pull.collector_params or {}).get("block_type") == "concept"
    assert preset.pull.enabled is True
    names = {f.name for f in preset.fields}
    assert {"symbol", "code", "股票代码", "所属概念"} <= names


def test_legacy_empty_marker_seeds_new_preset_once(tmp_path: Path) -> None:
    """老库空标记 (历史两张已播种) → 升级时补建一次 ext_gn_tdx, 删除后不复活。"""
    marker = tmp_path / "ext_data" / ".builtin_presets_seeded"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("", encoding="utf-8")
    store = ExtConfigStore(tmp_path)
    store.upsert(_concept_preset())
    store.upsert(_industry_preset())

    asyncio.run(ensure_builtin_presets(tmp_path))
    assert store.get("ext_gn_tdx") is not None, "老库升级未补建 QAtdx 概念预设"
    assert marker.read_text(encoding="utf-8").strip().splitlines() == [
        "ext_gn_ths", "ext_hy_ths", "ext_gn_tdx", "ext_hy_tdx",
    ]

    assert store.delete("ext_gn_tdx") is True
    asyncio.run(ensure_builtin_presets(tmp_path))
    assert store.get("ext_gn_tdx") is None, "已补建后删除的预设又被复活"


def test_legacy_empty_marker_does_not_resurrect_deleted_legacy_preset(tmp_path: Path) -> None:
    """老库空标记且用户已删除同花顺概念表 → 升级只补 ext_gn_tdx, 不复活旧表。"""
    marker = tmp_path / "ext_data" / ".builtin_presets_seeded"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("", encoding="utf-8")
    store = ExtConfigStore(tmp_path)
    store.upsert(_industry_preset())

    asyncio.run(ensure_builtin_presets(tmp_path))
    assert store.get("ext_gn_ths") is None, "老库删除过的预设被复活"
    assert store.get("ext_gn_tdx") is not None
    assert store.get("ext_hy_ths") is not None
    assert store.get("ext_hy_tdx") is not None


def test_custom_collector_pull_not_overwritten(tmp_path: Path) -> None:
    """采集器配方 (collector 非空、url 为空) 视为完整配置, 不被出厂配方覆盖。"""
    asyncio.run(ensure_builtin_presets(tmp_path))
    store = ExtConfigStore(tmp_path)
    config = store.get("ext_gn_tdx")
    assert config is not None and config.pull is not None
    config.pull.collector_params = {"block_type": "style"}
    store.upsert(config)

    asyncio.run(ensure_builtin_presets(tmp_path))
    refreshed = ExtConfigStore(tmp_path).get("ext_gn_tdx")
    assert refreshed is not None and refreshed.pull is not None
    assert refreshed.pull.collector == "qatdx.blocks"
    assert refreshed.pull.collector_params == {"block_type": "style"}, "用户改过的采集器参数被覆盖"


# ------------------------------------------------------- QAtdx 通达信行业预设
def test_tdx_industry_preset_uses_qatdx_collector() -> None:
    """ext_hy_tdx 走 QAtdx 行业采集器, 字段含通用「所属行业」。"""
    preset = _tdx_industry_preset()
    assert preset.id == "ext_hy_tdx"
    assert preset.mode == "snapshot"
    assert preset.pull is not None
    assert preset.pull.collector == "qatdx.industry"
    assert preset.pull.enabled is True
    names = {f.name for f in preset.fields}
    assert {"symbol", "code", "股票代码", "股票简称", "所属行业"} <= names


def test_existing_seed_marker_with_three_ids_adds_tdx_industry_once(tmp_path: Path) -> None:
    """已升级过 ext_gn_tdx 的老库 (标记含三行) → 补建一次 ext_hy_tdx, 删除后不复活。"""
    marker = tmp_path / "ext_data" / ".builtin_presets_seeded"
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text("ext_gn_ths\next_hy_ths\next_gn_tdx\n", encoding="utf-8")
    store = ExtConfigStore(tmp_path)
    store.upsert(_concept_preset())
    store.upsert(_industry_preset())
    store.upsert(_tdx_concept_preset())

    asyncio.run(ensure_builtin_presets(tmp_path))
    assert store.get("ext_hy_tdx") is not None, "老库升级未补建 QAtdx 行业预设"
    assert marker.read_text(encoding="utf-8").strip().splitlines() == [
        "ext_gn_ths", "ext_hy_ths", "ext_gn_tdx", "ext_hy_tdx",
    ]

    assert store.delete("ext_hy_tdx") is True
    asyncio.run(ensure_builtin_presets(tmp_path))
    assert store.get("ext_hy_tdx") is None, "已补建后删除的行业预设又被复活"


# ------------------------------------------------------- 固定盘后调度
def test_presets_default_to_fixed_after_close_schedule() -> None:
    """四张内置预设默认每日 17:30 (仅交易日) 固定时刻拉取。"""
    for preset in (_concept_preset(), _industry_preset(), _tdx_concept_preset(), _tdx_industry_preset()):
        pull = preset.pull
        assert pull is not None
        assert pull.enabled is True
        assert pull.schedule_time == "17:30"
        assert pull.schedule_period == "daily"
        assert pull.schedule_trading_only is True


def test_factory_schedule_migrated_once_and_user_changes_preserved(tmp_path: Path) -> None:
    """存量出厂间隔制配置 → 一次性迁移到 17:30; 用户改过的不动, 迁移后不反复改回。"""
    store = ExtConfigStore(tmp_path)
    legacy = _tdx_concept_preset()
    assert legacy.pull is not None
    legacy.pull.schedule_time = None
    legacy.pull.schedule_period = None
    legacy.pull.schedule_trading_only = False
    legacy.pull.schedule_minutes = 1440
    store.upsert(legacy)

    custom = _tdx_industry_preset()
    assert custom.pull is not None
    custom.pull.schedule_time = None
    custom.pull.schedule_period = None
    custom.pull.schedule_trading_only = False
    custom.pull.schedule_minutes = 720  # 用户自定义间隔 → 不迁移
    store.upsert(custom)

    asyncio.run(ensure_builtin_presets(tmp_path))

    migrated = ExtConfigStore(tmp_path).get("ext_gn_tdx")
    assert migrated is not None and migrated.pull is not None
    assert migrated.pull.schedule_time == "17:30"
    assert migrated.pull.schedule_period == "daily"
    assert migrated.pull.schedule_trading_only is True

    untouched = ExtConfigStore(tmp_path).get("ext_hy_tdx")
    assert untouched is not None and untouched.pull is not None
    assert untouched.pull.schedule_time is None
    assert untouched.pull.schedule_minutes == 720

    # 迁移标记存在后, 用户手动清空 schedule_time 不会被再次改回
    migrated.pull.schedule_time = None
    ExtConfigStore(tmp_path).upsert(migrated)
    asyncio.run(ensure_builtin_presets(tmp_path))
    assert ExtConfigStore(tmp_path).get("ext_gn_tdx").pull.schedule_time is None
