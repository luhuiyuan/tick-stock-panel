"""P266 涨停放量缩量规律（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p266_limit_volume_first_second_board",
    "name": "P266 涨停放量缩量规律",
    "description": "首板涨停且相对前日放量，次日二板缩量涨停买入；跌破MA5离场。按收盘价口径验证，不模拟盘中打板成交。",
    "tags": ["待实现策略", "P-266", "涨停", "量能"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p266_first_volume_second_shrink_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 3


def filter(df, params):
    return pl.lit(True)
