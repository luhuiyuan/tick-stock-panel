"""P009 涨停三绝之倍量不穿（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p009_limit_three_absolutes",
    "name": "P009 涨停三绝倍量不穿",
    "description": "低位倍量中大阳后回调不破其最低价，今日放量阳线突破该倍量阳最高价买入；跌破倍量阳最低价离场。",
    "tags": ["待实现策略", "P-009", "涨停三绝", "倍量不穿"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p009_double_vol_no_break_buy"]
EXIT_SIGNALS = ["csg_p009_break_event_low_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
