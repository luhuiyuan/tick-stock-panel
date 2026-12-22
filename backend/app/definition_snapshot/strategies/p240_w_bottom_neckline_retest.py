"""P-240-W底突破颈线后的洗盘（待实现策略转化）。落地突破颈线后首次缩量回踩不破。"""
import polars as pl

META = {
    "id": "p240_w_bottom_neckline_retest",
    "name": "P240 W底突破回踩颈线",
    "description": "双底低点接近且3日前收盘突破10日颈线，今日缩量回踩颈线不破并收阳买入，收盘跌破MA20离场。",
    "tags": ["待实现策略", "P240", "W底", "颈线回踩"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p240_w_bottom_neckline_retest_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
