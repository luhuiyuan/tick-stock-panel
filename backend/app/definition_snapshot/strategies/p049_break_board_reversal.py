"""P-049-断板反包战法（待实现策略转化）。日线代理：前日涨停、昨日断板、今日反包涨停。"""
import polars as pl

META = {
    "id": "p049_break_board_reversal",
    "name": "P049 断板反包",
    "description": "前日涨停、昨日未涨停且未跌停，今日再度涨停并收过昨日最高价时买入，最长持有1个交易日了结，跌破MA5止损。",
    "tags": ["待实现策略", "P049", "断板反包", "涨停"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p049_break_board_reversal_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 1


def filter(df, params):
    return pl.lit(True)
