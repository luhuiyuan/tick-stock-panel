"""P-004 底分型123战法（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p004_bottom_fractal_123",
    "name": "P004 底分型123战法",
    "description": "下跌后将三根K线构成底分型，放量突破底分型中低量K线最高价时买入；跌破MA10离场。",
    "tags": ["待实现策略", "P-004", "底分型", "反转"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"vol_ratio_5d": 0.5, "change_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p004_bottom_fractal_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
