"""QAtdx 行业采集器: 代码→中文层级路径、行聚合与采集器注册。"""
from __future__ import annotations

import polars as pl
from fastapi import FastAPI

from app.custom.qatdx_industry import (
    COLLECTOR_ID,
    QatdxIndustryCollector,
    UNCLASSIFIED_NAME,
    industries_to_rows,
    industry_display_name,
)
from app.custom.qatdx_industry.tdx_industry_map import TDX_INDUSTRY_NAMES
from app.extensions.loader import configure_backend_extensions


def test_industry_display_name_builds_three_level_path() -> None:
    assert industry_display_name("T010101") == "能源-煤炭-煤炭开采"
    assert industry_display_name("T1001") == "金融-银行"
    assert industry_display_name("T0701") == "制造-航空"
    assert industry_display_name("T1301") == "综企-综合类"


def test_industry_display_name_handles_unclassified_and_unknown() -> None:
    assert industry_display_name("T00") == UNCLASSIFIED_NAME
    assert industry_display_name("") == UNCLASSIFIED_NAME
    assert industry_display_name(None) == UNCLASSIFIED_NAME
    assert industry_display_name("T9999") == "T9999"
    # 二级未知但一级已知时, 仍保留已知层级并附原代码
    assert industry_display_name("T0199") == "能源-T0199"


def test_map_contains_all_known_three_level_prefixes() -> None:
    """映射表自身一致: 所有三级/二级代码都能回溯到一/二级名称。"""
    for code in TDX_INDUSTRY_NAMES:
        if len(code) >= 5:
            assert code[:3] in TDX_INDUSTRY_NAMES, f"{code} 缺一级名称"
        if len(code) == 7:
            assert code[:5] in TDX_INDUSTRY_NAMES, f"{code} 缺二级名称"


def test_industries_to_rows_maps_and_dedupes() -> None:
    frame = pl.DataFrame({
        "symbol": ["600000.SH", "000001.SZ", "688688.SH"],
        "industry_name": ["T1001", "T1001", "T00"],
    })
    rows = industries_to_rows(frame, {"600000.SH": "浦发银行", "000001.SZ": "平安银行"})
    by_symbol = {r["symbol"]: r for r in rows}
    assert set(by_symbol) == {"600000.SH", "000001.SZ", "688688.SH"}
    assert by_symbol["600000.SH"]["所属行业"] == "金融-银行"
    assert by_symbol["600000.SH"]["股票简称"] == "浦发银行"
    assert by_symbol["600000.SH"]["code"] == "600000"
    assert by_symbol["688688.SH"]["所属行业"] == UNCLASSIFIED_NAME
    assert by_symbol["688688.SH"]["股票简称"] == ""


def test_industries_to_rows_handles_empty_and_missing_columns() -> None:
    assert industries_to_rows(None) == []
    assert industries_to_rows(pl.DataFrame()) == []
    assert industries_to_rows(pl.DataFrame({"symbol": ["600000.SH"]})) == []


def test_collector_is_registered() -> None:
    registry, errors = configure_backend_extensions(FastAPI())
    assert not errors
    registered = registry.get_ext_collector(COLLECTOR_ID)
    assert registered is not None
    assert isinstance(registered.implementation, QatdxIndustryCollector)
