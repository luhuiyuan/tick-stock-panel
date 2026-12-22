"""P-219-首板回调样本统计：缩量分歧换手与成本（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p219_first_board_shrink_pullback",
    "name": "P219 首板次日缩量回调",
    "description": "昨日为首板（精确涨停且前一日未涨停），今日回调涨幅在-5%~3%之间、成交量≤首板日30%的缩量分歧买入；次日了结，止损 -5%。",
    "tags": ["待实现策略", "P219", "首板回调", "缩量"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p219_first_board_shrink_pullback_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 1


def filter(df, params):
    return pl.lit(True)
