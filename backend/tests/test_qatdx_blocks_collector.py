"""QAtdx 板块成分采集器: 行聚合与采集器注册。"""
from __future__ import annotations

import polars as pl
from fastapi import FastAPI

from app.custom.qatdx_blocks import COLLECTOR_ID, QatdxBlocksCollector, blocks_to_rows
from app.extensions.loader import configure_backend_extensions


def _frame() -> pl.DataFrame:
    return pl.DataFrame({
        "symbol": ["600000.SH", "600000.SH", "600000.SH", "000001.SZ", "000001.SZ", "300750.SZ"],
        "block_name": ["人工智能", "AI算力", "人工智能", "银行", "银行", "锂电池"],
        "block_type": ["concept", "concept", "style", "concept", "concept", "concept"],
    })


def test_blocks_to_rows_filters_type_and_joins_sorted() -> None:
    rows = blocks_to_rows(_frame(), {"600000.SH": "浦发银行", "000001.SZ": "平安银行"}, "concept")
    by_symbol = {r["symbol"]: r for r in rows}
    assert set(by_symbol) == {"600000.SH", "000001.SZ", "300750.SZ"}
    assert by_symbol["600000.SH"]["所属概念"] == "AI算力;人工智能"
    assert by_symbol["600000.SH"]["股票简称"] == "浦发银行"
    assert by_symbol["600000.SH"]["code"] == "600000"
    assert by_symbol["000001.SZ"]["所属概念"] == "银行"
    assert by_symbol["300750.SZ"]["股票简称"] == ""


def test_blocks_to_rows_handles_empty_and_missing_columns() -> None:
    assert blocks_to_rows(None) == []
    assert blocks_to_rows(pl.DataFrame()) == []
    assert blocks_to_rows(pl.DataFrame({"symbol": ["600000.SH"]})) == []


def test_collector_is_registered() -> None:
    registry, errors = configure_backend_extensions(FastAPI())
    assert not errors
    registered = registry.get_ext_collector(COLLECTOR_ID)
    assert registered is not None
    assert isinstance(registered.implementation, QatdxBlocksCollector)
