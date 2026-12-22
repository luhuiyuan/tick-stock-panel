"""P276 旗形反转：复杂回调中的中继形态（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p276_flag_reversal",
    "name": "P276 旗形反转",
    "description": "前段10日涨幅至少15%，随后10日高低点下移、振幅收缩且缩量形成下降旗形，今日放量阳线突破旗形上轨买入；跌破旗形下轨离场。",
    "tags": ["待实现策略", "P-276", "旗形", "中继形态"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p276_descending_flag_buy"]
EXIT_SIGNALS = ["csg_p276_fall_below_flag_low_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
