"""P-118 创新高不测顶创新低不抄底（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p118_ma50_trend",
    "name": "P118 50日线趋势跟踪",
    "description": "重新站稳向上的MA50后买入，收盘跌破MA5离场；不抄底创新低标的。",
    "tags": ["待实现策略", "P-118", "MA50", "趋势"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p118_ma50_slope_1d": 0.6, "vol_ratio_5d": 0.4},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p118_ma50_breakout"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 30


def filter(df, params):
    return pl.lit(True)
