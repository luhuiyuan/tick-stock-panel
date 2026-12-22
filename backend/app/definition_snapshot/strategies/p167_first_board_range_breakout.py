"""P167 首板次日高量区间突破（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p167_first_board_range_breakout",
    "name": "P167 首板次日高量区间突破",
    "description": "P167 首板后次日高量，随后8日守住高量K最低价与首板最低价，今日放量阳线突破高量K最高价买入；跌破首板最低价离场。",
    "tags": ['待实现策略', 'P-167', '首板', '高量区间'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p167_first_board_range_breakout_buy']
EXIT_SIGNALS = ['csg_p167_break_limit_low_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
