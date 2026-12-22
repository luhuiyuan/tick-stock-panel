"""P-022 MACD实战口诀（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p022_macd_hist_divergence",
    "name": "P022 MACD绿柱缩短金叉",
    "description": "MACD绿柱缩短且快慢线金叉时买入；红柱缩短叠加放量滞涨时离场。",
    "tags": ["待实现策略", "P-022", "MACD"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p022_hist_delta_1d": 1.0},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p022_green_shrink_golden_buy"]
EXIT_SIGNALS = ["csg_p022_red_shrink_stall_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
