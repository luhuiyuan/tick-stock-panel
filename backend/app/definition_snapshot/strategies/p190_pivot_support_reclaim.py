"""P-190-Mr.T收盘价支撑阻力法（待实现策略转化，日线做多代理）。"""
import polars as pl

META = {
    "id": "p190_pivot_support_reclaim",
    "name": "P190 收盘价摆动高点突破回踩确认",
    "description": "以收盘价三K摆动高点为关键位，近10日收盘突破该位后回踩关键位盘中假跌破、收盘重新站上并收阳时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P190", "支撑阻力", "收盘价"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p190_pivot_support_reclaim_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
