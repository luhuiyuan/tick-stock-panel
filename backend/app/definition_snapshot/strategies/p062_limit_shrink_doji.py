"""P-062-涨停十字星战法（待实现策略转化）。涨停后缩量十字星，次日放量上破其高点买入。"""
import polars as pl

META = {
    "id": "p062_limit_shrink_doji",
    "name": "P062 涨停缩量十字星突破",
    "description": "涨停次日收缩量带上下影十字星，再过一日放量收上十字星最高价买入，跌破MA5止损。",
    "tags": ["待实现策略", "P062", "涨停", "十字星"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p062_limit_shrink_doji_breakout_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
