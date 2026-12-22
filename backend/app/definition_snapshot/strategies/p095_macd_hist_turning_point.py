"""P095 MACD红绿柱拐点（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p095_macd_hist_turning_point",
    "name": "P095 MACD红绿柱拐点",
    "description": "以近20日最长绿柱对应K线高点为压力线，收盘突破该压力线买入；以近20日最高红柱对应K线低点为支撑线，收盘跌破该支撑线离场。",
    "tags": ["待实现策略", "P-095", "MACD", "红绿柱"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "macd_hist": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p095_green_peak_breakout"]
EXIT_SIGNALS = ["csg_p095_red_peak_breakdown"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
