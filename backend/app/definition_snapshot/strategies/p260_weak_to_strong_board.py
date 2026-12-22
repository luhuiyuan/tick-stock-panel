"""P-260-弱转强打板（待实现策略转化）。日线代理：昨日放量非一字涨停，今日高开再封涨停买入。"""
import polars as pl

META = {
    "id": "p260_weak_to_strong_board",
    "name": "P260 弱转强放量板",
    "description": "昨日放量非一字涨停，今日高开且再度封涨停时买入，最长持有1个交易日了结，跌破MA5止损。",
    "tags": ["待实现策略", "P260", "涨停", "弱转强"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p260_weak_to_strong_limit_up_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 1


def filter(df, params):
    return pl.lit(True)
