"""Offline tests for the gpcw statement field map (income / balance / cash / metrics)."""
from __future__ import annotations

import struct

import polars as pl
import pytest

from app.plugins.qatdx import archive_cache, statements


def _dat(period: int, rows: list[tuple[str, dict[int, float]]], *, width: int = 658) -> bytes:
    """Build one gpcw DAT; ``rows`` = [(code, {field_number: value})]."""
    header = struct.pack("<hIH3I", 0, period, len(rows), 0, width * 4, 0)
    index_size = struct.calcsize("<6scI")
    base = len(header) + index_size * len(rows)
    index = b""
    body = b""
    for position, (code, fields) in enumerate(rows):
        index += struct.pack("<6scI", code.encode(), b"\x01", base + width * 4 * position)
        values = [0.0] * width
        for number, value in fields.items():
            values[number - 1] = value
        body += struct.pack(f"<{width}f", *values)
    return header + index + body


_BASE_FIELDS = {
    1: 2.0,     # 基本每股收益
    4: 20.0,    # 每股净资产
    8: 500.0,   # 货币资金
    11: 30.0,   # 应收账款
    17: 80.0,   # 存货
    21: 700.0,  # 流动资产
    39: 300.0,  # 非流动资产
    40: 1000.0,  # 总资产
    54: 300.0,  # 流动负债
    62: 100.0,  # 非流动负债
    63: 400.0,  # 负债合计
    69: 50.0,   # 少数股东权益
    72: 600.0,  # 所有者权益合计
    74: 900.0,  # 营业收入
    75: 540.0,  # 营业成本
    86: 260.0,  # 营业利润
    92: 250.0,  # 利润总额
    93: 50.0,   # 所得税
    95: 200.0,  # 净利润
    96: 180.0,  # 归母净利润
    107: 210.0,  # 经营现金流净额
    114: 60.0,  # 购建固定资产支出
    119: -70.0,  # 投资现金流净额
    128: -30.0,  # 筹资现金流净额
    131: 110.0,  # 现金净增加额
    238: 1_000.0,
    239: 800.0,
    314: 240401.0,
}


def test_fields_map_to_canonical_columns():
    rows = statements.parse_archive(_dat(20231231, [("600000", _BASE_FIELDS)]))
    assert len(rows) == 1
    row = rows[0]
    assert row["period_end"].isoformat() == "2023-12-31"
    assert row["announce_date"].isoformat() == "2024-04-01"
    assert row["total_assets"] == 1000.0
    assert row["total_liabilities"] == 400.0
    assert row["total_equity"] == 600.0
    assert row["revenue"] == 900.0
    assert row["operating_cost"] == 540.0
    assert row["net_income"] == 200.0
    assert row["net_income_attributable"] == 180.0
    assert row["net_operating_cash_flow"] == 210.0
    assert row["capex"] == 60.0
    assert row["cash_and_equivalents"] == 500.0
    # 恒等式在这个合成行上成立
    assert row["total_liabilities"] + row["total_equity"] == row["total_assets"]


def test_short_rows_skip_missing_fields_instead_of_failing():
    """Rows narrower than the announcement slot must not fail the archive."""
    rows = statements.parse_archive(
        _dat(19921231, [("600000", {40: 10.0})], width=264)
    )
    assert rows[0]["total_assets"] == 10.0
    assert rows[0]["announce_date"] is None


@pytest.fixture
def frame():
    rows = []
    for period, revenue, cost, net in (
        (20230930, 800.0, 500.0, 150.0),
        (20240930, 1000.0, 600.0, 180.0),
    ):
        fields = dict(_BASE_FIELDS)
        fields.update({74: revenue, 75: cost, 95: net, 96: net * 0.9})
        code = statements.parse_archive(_dat(period, [("600000", fields)]))[0]
        code["symbol"] = "600000.SH"
        rows.append(code)
    return pl.DataFrame(rows, schema_overrides={"period_end": pl.Date, "announce_date": pl.Date})


def test_statement_tables_keep_contract_columns(frame):
    income = statements._statement_frame("income", frame)
    assert {"revenue", "operating_cost", "net_income", "net_income_attributable"} <= set(income.columns)
    balance = statements._statement_frame("balance_sheet", frame)
    assert {"total_assets", "total_liabilities", "total_equity"} <= set(balance.columns)
    cash = statements._statement_frame("cash_flow", frame)
    assert {"net_operating_cash_flow", "net_investing_cash_flow", "capex"} <= set(cash.columns)


def test_metrics_are_computed_from_statements(frame):
    metrics = statements._metrics_frame(frame).sort("period_end")
    latest = metrics.row(-1, named=True)
    assert latest["gross_margin"] == pytest.approx((1000.0 - 600.0) / 1000.0 * 100, abs=1e-4)
    assert latest["net_margin"] == pytest.approx(18.0, abs=1e-4)
    assert latest["debt_to_asset_ratio"] == pytest.approx(40.0, abs=1e-4)
    # 归母净利 / 归母权益(600 - 50)
    assert latest["roe"] == pytest.approx(162.0 / 550.0 * 100, abs=1e-4)
    assert latest["revenue_yoy"] == pytest.approx(25.0, abs=1e-4)
    assert latest["net_income_yoy"] == pytest.approx(20.0, abs=1e-4)
    assert latest["operating_cash_to_revenue"] == pytest.approx(21.0, abs=1e-4)
    # 第一年没有上年同期, 同比留空而不是写 0
    assert metrics.row(0, named=True)["revenue_yoy"] is None


def test_metrics_are_consumable_by_provider(frame, monkeypatch):
    class Cache:
        def read(self, symbols, *, latest_only=False, columns=None):
            return frame

    monkeypatch.setattr(archive_cache, "get_cache", lambda: Cache())
    out = statements.fetch_statements("metrics", ["600000.SH"], latest_only=False)
    assert out.height == 2
    assert set(statements.METRIC_COLUMNS) <= set(out.columns)


def test_without_cache_statements_are_empty_not_fatal(monkeypatch):
    monkeypatch.setattr(archive_cache, "get_cache", lambda: None)
    assert statements.fetch_statements("income", ["600000.SH"]).is_empty()
