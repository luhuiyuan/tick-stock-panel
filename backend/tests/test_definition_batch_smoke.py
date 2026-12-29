"""批量定义导入冒烟：复用白名单/依赖列/ext_data 签名，并报告真实进度。"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from app.config import settings
from app.definitions import smoke_definition
from app.services import config_backup


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(settings, "data_dir", tmp_path)
    from app.factors import ext_factors

    ext_factors._sync_state = None
    yield
    ext_factors._sync_state = None


def _write_ext_configs(root: Path) -> None:
    for i in range(5):
        config = {
            "id": f"ext_batch_{i}",
            "label": f"批量测试扩展{i}",
            "mode": "timeseries",
            "fields": [{"name": "score", "dtype": "float", "label": "分数"}],
        }
        path = root / "ext_data" / f"ext_batch_{i}" / "config.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(config, ensure_ascii=False), encoding="utf-8")


def _signal_def(i: int) -> dict:
    return {
        "id": f"cs_batch_{i}",
        "name": f"批量信号{i}",
        "kind": "entry",
        "timeframe": "daily",
        "conditions": [{"left": "close", "op": ">", "right": "field:ma20"}],
    }


def _factor_def(i: int) -> dict:
    return {
        "id": f"uf_batch_{i}",
        "label": f"批量因子{i}",
        "kind": "custom",
        "lang": "dsl",
        "formula": "close / open",
        "status": "active",
    }


def _strategy_source(i: int) -> str:
    return (
        f'META = {{"id": "custom_batch_{i}", "name": "batch{i}", '
        '"description": "", "tags": []}\n\n'
        "import polars as pl\n\ndef compute(df: pl.DataFrame) -> pl.DataFrame:\n"
        "    return df\n"
    )


def _write_definitions(root: Path, signals: int, factors: int, strategies: int = 0) -> None:
    for i in range(signals):
        path = root / "user_data" / "custom_signals" / f"cs_batch_{i}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_signal_def(i), ensure_ascii=False), encoding="utf-8")
    for i in range(factors):
        path = root / "user_data" / "custom_factors" / f"uf_batch_{i}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(_factor_def(i), ensure_ascii=False), encoding="utf-8")
    for i in range(strategies):
        path = root / "strategies" / "custom" / f"custom_batch_{i}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_strategy_source(i), encoding="utf-8")


def _smoke_by_file(applied: dict) -> dict[str, dict]:
    return {
        item["file"].rsplit("/", 1)[-1]: item
        for category in applied["categories"]
        for item in category.get("smoke", [])
    }


def test_1545_definitions_import_progress_and_batch_smoke_performance(
    tmp_path: Path, monkeypatch,
) -> None:
    from app.services import ext_data
    from app.strategy import custom_signals
    import app.definitions as definitions

    source = tmp_path / "source"
    target = tmp_path / "target"
    _write_ext_configs(target)
    _write_definitions(source, signals=843, factors=507, strategies=195)
    # build_backup 只导出定义类别，ext_data 目录无需进入备份包。
    monkeypatch.setattr(settings, "data_dir", source)
    archive, _ = config_backup.build_backup(
        categories=["strategies", "custom_signals", "custom_factors"],
    )
    monkeypatch.setattr(settings, "data_dir", target)

    scan_calls = 0
    original_scan = ext_data._scan_ext_config_dir_signature

    def counted_scan(base: Path):
        nonlocal scan_calls
        scan_calls += 1
        return original_scan(base)

    allowed_calls = 0
    original_allowed = custom_signals._compute_allowed_fields

    def counted_allowed(*args, **kwargs):
        nonlocal allowed_calls
        allowed_calls += 1
        return original_allowed(*args, **kwargs)

    known_calls = 0
    original_known = definitions._compute_known_input_columns

    def counted_known():
        nonlocal known_calls
        known_calls += 1
        return original_known()

    monkeypatch.setattr(ext_data, "_scan_ext_config_dir_signature", counted_scan)
    monkeypatch.setattr(custom_signals, "_compute_allowed_fields", counted_allowed)
    monkeypatch.setattr(definitions, "_compute_known_input_columns", counted_known)

    progress: list[dict] = []
    started = time.perf_counter()
    applied = config_backup.apply_archive(
        archive,
        categories=["strategies", "custom_signals", "custom_factors"],
        progress_cb=progress.append,
    )
    elapsed = time.perf_counter() - started

    imported = sum(category.get("imported", 0) for category in applied["categories"])
    failed = sum(len(category.get("failed", [])) for category in applied["categories"])
    smoke = _smoke_by_file(applied)
    assert imported == 1545
    assert failed == 0
    assert len(smoke) == 1350
    assert all(item["ok"] for item in smoke.values())
    assert smoke["cs_batch_0.json"]["dependencies"] == ["close", "ma20"]
    assert smoke["uf_batch_0.json"]["dependencies"] == ["close", "open"]

    assert scan_calls == 1
    assert allowed_calls == 1
    assert known_calls == 1

    assert progress[0]["current"] == 0
    assert progress[0]["total"] == 1545
    assert progress[0]["percent"] == 0.0
    assert progress[-1]["current"] == 1545
    assert progress[-1]["total"] == 1545
    assert progress[-1]["percent"] == 100.0
    currents = [item["current"] for item in progress]
    assert currents == sorted(currents)
    assert any(0 < item["percent"] < 100.0 for item in progress)
    assert all({"current", "total", "percent"} <= set(item) for item in progress)
    # 本地 1545 定义应在数秒级完成；优化前单条重复 ext_data 签名 stat 会到分钟级。
    assert elapsed < 30.0, f"1545 个定义导入耗时 {elapsed:.2f}s"


def test_batch_smoke_dependency_validation_matches_single_smoke(
    tmp_path: Path, monkeypatch,
) -> None:
    source = tmp_path / "source"
    target = tmp_path / "target"
    _write_ext_configs(target)
    defs = {
        "cs_good.json": ("signal", _signal_def(0)),
        "cs_unknown_left.json": ("signal", {
            "id": "cs_unknown_left", "name": "坏字段", "kind": "entry",
            "timeframe": "daily",
            "conditions": [{"left": "cloes", "op": ">", "right": 0}],
        }),
        "cs_unknown_right.json": ("signal", {
            "id": "cs_unknown_right", "name": "坏右值", "kind": "entry",
            "timeframe": "daily",
            "conditions": [{"left": "close", "op": ">", "right": "field:cloes"}],
        }),
        "uf_good.json": ("factor", _factor_def(0)),
        "uf_unknown.json": ("factor", {
            "id": "uf_unknown", "label": "坏因子", "kind": "custom",
            "lang": "python",
            "formula": 'ctx.col("cloes") + 1',
            "status": "active",
        }),
    }
    for filename, (kind, definition) in defs.items():
        subdir = "custom_signals" if kind == "signal" else "custom_factors"
        path = source / "user_data" / subdir / filename
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(definition, ensure_ascii=False), encoding="utf-8")

    monkeypatch.setattr(settings, "data_dir", target)
    expected = {
        filename: smoke_definition(kind, definition)
        for filename, (kind, definition) in defs.items()
    }
    monkeypatch.setattr(settings, "data_dir", source)
    archive, _ = config_backup.build_backup(categories=["custom_signals", "custom_factors"])
    monkeypatch.setattr(settings, "data_dir", target)
    applied = config_backup.apply_archive(
        archive, categories=["custom_signals", "custom_factors"],
    )
    actual = _smoke_by_file(applied)
    for filename, expected_result in expected.items():
        got = {k: v for k, v in actual[filename].items() if k != "file"}
        assert got == expected_result, filename
