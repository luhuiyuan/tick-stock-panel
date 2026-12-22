"""P038 下降楔形与下降通道（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p038_falling_wedge_breakout",
    "name": "P038 下降楔形与下降通道",
    "description": "此前6日与近6日对比高低点下移、上轨下移幅度大于下轨且振幅收敛构成下降楔形，今日放量阳线突破楔形上轨买入；跌破楔形下轨离场。",
    "tags": ["待实现策略", "P-038", "下降楔形", "形态突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p038_falling_wedge_buy"]
EXIT_SIGNALS = ["csg_p038_fall_below_lower_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
