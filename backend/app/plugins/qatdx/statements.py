"""TDX gpcw statement fields: the 1..264 layout behind the share fields.

The archive the share parser already reads is not a share-only file: every row
carries the full three statements of one company for one report period. Only
fields 238/239 (shares) and 314 (announcement) were being read, which is why
``metrics``/``income``/``balance_sheet``/``cash_flow`` used to sit empty while
``shares`` had 27万 rows.

Field numbering follows the classic 264-field TDX layout. It was not trusted on
faith — every field used here was checked against the whole 2026Q3 universe:

* ``63 + 72 == 73`` (负债 + 权益 = 资产) matched 5 590/5 590 rows exactly.
* ``107 + 119 + 128 + 129 == 131`` (经营+投资+筹资+汇率 = 现金净增加) matched
  97.4% exactly and 100% within 0.1%.
* ``133 - 132 == 131`` (期末 - 期初 = 净增加) matched 99.95% exactly.
* ``92 - 93 == 95`` (利润总额 - 所得税 = 净利润) matched 99.91% exactly.
* ``72 - 69 == 271`` (权益 - 少数股东权益 = 归母权益) matched 100% exactly.
* Independent cross-check against the broker snapshot (``get_finance_info``):
  10/10 symbols matched on 总资产/流动资产/固定资产/无形资产/流动负债/主营收入/
  营业成本/应收账款/营业利润/经营现金流 at a constant unit ratio.
* Plausibility on 2025 annual: 茅台 货币资金 517 亿 / 毛利率 91.2% / ROE 33.7% /
  资产负债率 16.4%; 浦发 货币资金 5 529 亿 / 资产负债率 91.8%; 格力 29.8% 毛利率.

Amounts are in **yuan**, per-share figures in yuan, ratio fields in percent.
Report-period income/cash-flow figures are year-to-date cumulative, not single
quarter.
"""
from __future__ import annotations

import logging
from datetime import date
from math import isfinite
from struct import Struct
from typing import Iterable

import polars as pl

from .share_history import _FLOAT, _HEADER, _INDEX, _announcement_date, _archive_payload

logger = logging.getLogger(__name__)

_ANNOUNCE_FIELD = 314
_TOTAL_SHARES_FIELD = 238
_FLOAT_SHARES_FIELD = 239

# 1-based field number → canonical column name. Only fields whose semantics were
# verified are listed; unlisted numbers stay unread rather than guessed.
FIELD_INDEX: dict[str, int] = {
    # 每股指标
    "basic_eps": 1,
    "eps_deducted": 2,
    "bps": 4,
    "roe": 6,
    "ocf_per_share": 7,
    # 资产负债表 —— 资产
    "cash_and_equivalents": 8,
    "trading_financial_assets": 9,
    "notes_receivable": 10,
    "accounts_receivable": 11,
    "prepayments": 12,
    "other_receivables": 13,
    "inventory": 17,
    "total_current_assets": 21,
    "long_term_equity_investment": 25,
    "fixed_assets": 27,
    "construction_in_progress": 28,
    "intangible_assets": 33,
    "goodwill": 35,
    "deferred_tax_assets": 37,
    "total_non_current_assets": 39,
    "total_assets": 40,
    # 资产负债表 —— 负债
    "short_term_loans": 41,
    "notes_payable": 43,
    "accounts_payable": 44,
    "advances_from_customers": 45,
    "payroll_payable": 46,
    "taxes_payable": 47,
    "total_current_liabilities": 54,
    "long_term_loans": 55,
    "bonds_payable": 56,
    "total_non_current_liabilities": 62,
    "total_liabilities": 63,
    # 资产负债表 —— 权益
    "paid_in_capital": 64,
    "capital_reserve": 65,
    "surplus_reserve": 66,
    "treasury_stock": 67,
    "retained_earnings": 68,
    "minority_interest": 69,
    "total_equity": 72,
    "total_liabilities_and_equity": 73,
    # 利润表
    "revenue": 74,
    "operating_cost": 75,
    "taxes_and_surcharges": 76,
    "selling_expense": 77,
    "admin_expense": 78,
    "financial_expense": 80,
    "asset_impairment": 81,
    "fair_value_gain": 82,
    "investment_income": 83,
    "operating_profit": 86,
    "non_operating_income": 88,
    "non_operating_expense": 89,
    "total_profit": 92,
    "income_tax": 93,
    "net_income": 95,
    "net_income_attributable": 96,
    "minority_profit": 97,
    # 现金流量表
    "cash_received_from_sales": 98,
    "operating_cf_inflow": 101,
    "operating_cf_outflow": 106,
    "net_operating_cash_flow": 107,
    "investing_cf_inflow": 113,
    "capex": 114,
    "investing_cf_outflow": 118,
    "net_investing_cash_flow": 119,
    "financing_cf_inflow": 123,
    "dividends_and_interest_paid": 125,
    "financing_cf_outflow": 127,
    "net_financing_cash_flow": 128,
    "fx_effect_on_cash": 129,
    "net_cash_change": 131,
    "cash_beginning": 132,
    "cash_ending": 133,
    "depreciation": 136,
    "intangible_amortization": 137,
    "long_term_prepaid_amortization": 138,
}

# 面板契约列（与 fuyao/tickflow 口径同名），按表分组。
INCOME_COLUMNS = [
    "revenue", "operating_cost", "taxes_and_surcharges", "selling_expense",
    "admin_expense", "financial_expense", "asset_impairment", "fair_value_gain",
    "investment_income", "operating_profit", "non_operating_income",
    "non_operating_expense", "total_profit", "income_tax", "net_income",
    "net_income_attributable", "minority_profit", "eps_deducted",
]
BALANCE_COLUMNS = [
    "total_assets", "total_liabilities", "total_equity", "total_current_assets",
    "total_non_current_assets", "cash_and_equivalents", "accounts_receivable",
    "inventory", "fixed_assets", "intangible_assets", "goodwill",
    "construction_in_progress", "short_term_loans", "long_term_loans",
    "accounts_payable", "advances_from_customers", "paid_in_capital",
    "capital_reserve", "retained_earnings", "minority_interest", "treasury_stock",
]
CASHFLOW_COLUMNS = [
    "net_operating_cash_flow", "net_investing_cash_flow", "net_financing_cash_flow",
    "net_cash_change", "capex", "depreciation", "intangible_amortization",
    "dividends_and_interest_paid", "cash_ending", "fx_effect_on_cash",
]
METRIC_COLUMNS = [
    "roe", "roa", "gross_margin", "net_margin", "debt_to_asset_ratio",
    "revenue_yoy", "net_income_yoy", "operating_cash_to_revenue", "eps", "bps",
]
TABLE_COLUMNS: dict[str, list[str]] = {
    "income": INCOME_COLUMNS,
    "balance_sheet": BALANCE_COLUMNS,
    "cash_flow": CASHFLOW_COLUMNS,
    "metrics": METRIC_COLUMNS,
}

SLICE_COLUMNS = list(FIELD_INDEX)


def _finite(value: float) -> float | None:
    return value if isfinite(value) else None


def parse_archive(payload: bytes, *, codes: set[str] | None = None) -> list[dict]:
    """Read one gpcw DAT/ZIP into per-company rows (bare 6-digit code key).

    ``codes=None`` keeps every row, which is what the period cache wants: one
    immutable slice per report period that any later symbol query can reuse.
    A row is unpacked once and indexed by position — field-by-field ``Struct``
    calls would cost hundreds of thousands of unpacks per archive.
    """
    payload = _archive_payload(payload)
    if len(payload) < _HEADER.size:
        raise ValueError("Incomplete TDX financial header")
    _, report_date, count, _, row_size, _ = _HEADER.unpack_from(payload)
    period_end = date(report_date // 10_000, report_date // 100 % 100, report_date % 100)
    index_end = _HEADER.size + count * _INDEX.size
    if index_end > len(payload) or row_size % _FLOAT.size or row_size < _FLOAT_SHARES_FIELD * _FLOAT.size:
        raise ValueError("Invalid TDX financial index or share record size")
    width = row_size // _FLOAT.size
    unpack = Struct(f"<{width}f").unpack_from

    # Old periods simply do not have every field; skip what the row cannot hold
    # instead of failing the whole archive.
    wanted = [(name, index) for name, index in FIELD_INDEX.items() if index <= width]
    announce_ok = _ANNOUNCE_FIELD <= width
    rows: list[dict] = []
    for pos in range(_HEADER.size, index_end, _INDEX.size):
        raw_code, _, offset = _INDEX.unpack_from(payload, pos)
        if offset < index_end or offset + row_size > len(payload):
            raise ValueError("TDX financial row offset outside data section")
        code = raw_code.decode("ascii")
        if codes is not None and code not in codes:
            continue
        values = unpack(payload, offset)
        row = {
            "code": code,
            "period_end": period_end,
            "announce_date": (
                _announcement_date(values[_ANNOUNCE_FIELD - 1], period_end) if announce_ok else None
            ),
            "total_shares": _finite(values[_TOTAL_SHARES_FIELD - 1]),
            "float_shares": _finite(values[_FLOAT_SHARES_FIELD - 1]),
        }
        for name, index in wanted:
            row[name] = _finite(values[index - 1])
        rows.append(row)
    return _dedupe(rows)


def _dedupe(rows: list[dict]) -> list[dict]:
    """Collapse repeated codes in one archive into a single row.

    A+H companies (比亚迪/中国平安/长城汽车/中国移动…) are listed more than once
    per archive — the H-share entry repeats the A-share numbers verbatim. Keeping
    both silently inflated every statement table by ~5 rows per period.
    """
    if not rows:
        return rows
    seen: dict[str, int] = {}
    unique: list[dict] = []
    for row in rows:
        position = seen.get(row["code"])
        if position is None:
            seen[row["code"]] = len(unique)
            unique.append(row)
            continue
        # Same code twice: keep the row that actually carries figures.
        if _filled(row) > _filled(unique[position]):
            unique[position] = row
    return unique


def _filled(row: dict) -> int:
    return sum(value is not None for value in row.values())


def _statement_frame(table: str, rows: pl.DataFrame) -> pl.DataFrame:
    """Slice one table's columns out of the wide slice frame."""
    columns = TABLE_COLUMNS[table]
    keep = ["symbol", "period_end", "announce_date"] + [
        column for column in columns if column in rows.columns
    ]
    frame = rows.select(keep)
    return frame.filter(
        pl.any_horizontal([pl.col(c).is_not_null() for c in columns if c in frame.columns])
    )


def _ratio(numerator: pl.Expr, denominator: pl.Expr) -> pl.Expr:
    """Percent ratio that stays null when the denominator is zero/absent."""
    return (
        pl.when(denominator.is_null() | (denominator == 0))
        .then(None)
        .otherwise(numerator / denominator * 100)
        .round(4)
    )


def _metrics_frame(rows: pl.DataFrame) -> pl.DataFrame:
    """Derive panel metrics from the statements instead of trusting ratio fields.

    YoY compares the same report period one year back, so it needs the full
    history — the caller always passes an uncapped frame.
    """
    # Align last year's row onto this year's period_end: shifting forward means
    # the value stored at key t is the one reported at t - 1y. (Shifting the
    # frame backward instead would pair each period with its own value.)
    prior = rows.select(
        pl.col("symbol"),
        (pl.col("period_end").dt.offset_by("1y")).alias("period_end"),
        pl.col("revenue").alias("revenue_prior"),
        pl.col("net_income").alias("net_income_prior"),
    )
    frame = rows.join(prior, on=["symbol", "period_end"], how="left")
    equity_attributable = pl.col("total_equity") - pl.col("minority_interest")
    frame = frame.with_columns(
        _ratio(pl.col("net_income_attributable"), equity_attributable).alias("roe"),
        _ratio(pl.col("net_income"), pl.col("total_assets")).alias("roa"),
        _ratio(pl.col("revenue") - pl.col("operating_cost"), pl.col("revenue")).alias("gross_margin"),
        _ratio(pl.col("net_income"), pl.col("revenue")).alias("net_margin"),
        _ratio(pl.col("total_liabilities"), pl.col("total_assets")).alias("debt_to_asset_ratio"),
        _ratio(
            pl.col("revenue") - pl.col("revenue_prior"), pl.col("revenue_prior")
        ).alias("revenue_yoy"),
        _ratio(
            pl.col("net_income") - pl.col("net_income_prior"), pl.col("net_income_prior").abs()
        ).alias("net_income_yoy"),
        _ratio(
            pl.col("net_operating_cash_flow"), pl.col("revenue")
        ).alias("operating_cash_to_revenue"),
        pl.col("basic_eps").alias("eps"),
        pl.col("bps"),
    )
    return frame.select(["symbol", "period_end", "announce_date", *METRIC_COLUMNS])


def fetch_statements(
    table: str,
    symbols: Iterable[str],
    *,
    latest_only: bool = False,
) -> pl.DataFrame:
    """Build one panel table for ``symbols`` from the local gpcw slices."""
    from . import archive_cache

    cache = archive_cache.get_cache()
    if cache is None:
        logger.info("qatdx %s: gpcw 缓存未启用, 跳过", table)
        return pl.DataFrame()
    if table not in TABLE_COLUMNS:
        return pl.DataFrame()
    symbols = list(symbols)
    if not symbols:
        return pl.DataFrame()

    # metrics needs the prior-year period for YoY, so it always reads history.
    window = latest_only and table != "metrics"
    rows = cache.read(symbols, latest_only=window, columns=SLICE_COLUMNS)
    if rows.is_empty():
        return pl.DataFrame()
    if table == "metrics":
        rows = rows.filter(
            pl.any_horizontal([
                pl.col(c).is_not_null() for c in ("revenue", "total_assets", "net_income")
            ])
        )
        if rows.is_empty():
            return pl.DataFrame()
        frame = _metrics_frame(rows)
        if latest_only:
            frame = _latest_periods(frame, 3)
        return frame
    frame = _statement_frame(table, rows)
    if latest_only:
        frame = _latest_periods(frame, 3)
    return frame


def _latest_periods(frame: pl.DataFrame, count: int) -> pl.DataFrame:
    cutoff = (
        frame.select("period_end").unique().sort("period_end", descending=True)
        .head(count).select("period_end")
    )
    return frame.join(cutoff, on="period_end", how="semi")
