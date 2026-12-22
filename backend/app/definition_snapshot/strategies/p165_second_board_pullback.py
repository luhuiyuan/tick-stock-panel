"""P165 二板回调低吸战法（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p165_second_board_pullback",
    "name": "P165 二板回调低吸战法",
    "description": "近15日内出现二连板，二板次日高开放量收阴，随后回调出现至少3个创新低K线且不跌破首板涨停价1/2低吸线，止跌收阳确认低吸；跌破MA5离场。",
    "tags": ["待实现策略", "P-165", "二板", "回调低吸"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p165_second_board_pullback_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
