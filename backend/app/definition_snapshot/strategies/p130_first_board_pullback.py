"""P130 首板回马枪低吸（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p130_first_board_pullback",
    "name": "P130 首板回马枪低吸",
    "description": "P130 低位放量首板后调整首日最大量、近9日最低回踩首板开盘价3%以内且缩量至首日量1/3以下，探底收阳确认买入；跌破首板开盘价离场。",
    "tags": ['待实现策略', 'P-130', '首板', '回马枪'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p130_first_board_pullback_buy']
EXIT_SIGNALS = ['csg_p130_break_limit_open_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
