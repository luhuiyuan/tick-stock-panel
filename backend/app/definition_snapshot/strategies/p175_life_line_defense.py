"""P175 生命线防守位战法（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p175_life_line_defense",
    "name": "P175 生命线防守位战法",
    "description": "以最近一根不再创新低日（0号）往前第3根K线的最高价为压力线，收盘突破并收阳买入；以最近一根不再创新高日（0号）往前第3根K线的最低价为生命线，收盘跌破离场。",
    "tags": ["待实现策略", "P-175", "生命线", "防守位"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p175_break_pressure_buy"]
EXIT_SIGNALS = ["csg_p175_break_defense_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
