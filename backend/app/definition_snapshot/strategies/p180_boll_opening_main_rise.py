"""P-180 布林带开口主升与触轨背离（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p180_boll_opening_main_rise",
    "name": "P180 布林带开口主升",
    "description": "布林带挤压后中轨上拐、上轨上扬、下轨向下张口，放量阳线突破上轨时买入；跌破中轨且中轨走平或向下离场。",
    "tags": ["待实现策略", "P-180", "BOLL", "开口"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p150_ma20_slope_1d": 0.5, "uf_p174_upper_slope_1d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p180_boll_opening_breakout_buy"]
EXIT_SIGNALS = ["csg_p180_break_mid_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
