"""P-142 涨停回马枪战法（试点转化）。"""
import polars as pl

META = {
    "id": "p142_limit_up_pullback",
    "name": "P142 涨停回马枪",
    "description": "近5日涨停后未连板，回踩涨停日开盘价不破且缩量至量比0.5以下；收盘跌破涨停日最低价止损。",
    "tags": ["试点转化", "P-142", "涨停回马枪", "缩量回踩"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"vol_ratio_5d": -1.0, "change_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p142_limit_up_pullback_buy"]
EXIT_SIGNALS = ["csg_p142_break_limit_up_low_exit"]
STOP_LOSS = -0.07
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
