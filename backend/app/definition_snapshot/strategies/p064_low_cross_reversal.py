"""P-064-三种十字星与变盘方向（待实现策略转化）。低位新低十字星后次日阳线放量反包。"""
import polars as pl

META = {
    "id": "p064_low_cross_reversal",
    "name": "P064 低位十字星反包",
    "description": "60日低位出现新低带上下影十字星，次日放量收阳并突破十字星最高价买入，跌破MA5止损。",
    "tags": ["待实现策略", "P064", "十字星", "低位反转"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p064_low_newlow_cross_reversal_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
