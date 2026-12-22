"""P-107 创业板ETF跌破60日线卖出（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p107_chinext_etf_ma60_timing",
    "name": "P107 创业板ETF60日均线择时",
    "description": "收盘站上MA60买入、收盘跌破MA60卖出；单标的日线择时，次日按回测规则执行。",
    "tags": ["待实现策略", "P107", "均线择时"],
    "asset_types": ["etf"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p020_above_ma60"]
EXIT_SIGNALS = ["csg_p020_below_ma60"]
STOP_LOSS = -0.15
MAX_HOLD_DAYS = 250


def filter(df, params):
    return pl.lit(True)
