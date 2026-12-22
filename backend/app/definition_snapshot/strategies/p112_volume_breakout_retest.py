"""P-112-放量突破前高易回踩（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p112_volume_breakout_retest",
    "name": "P112 放量突破前高回踩守住",
    "description": "近20日内曾以3倍20日均量突破前60日高点，回踩前高时最低触及该价位、收盘守住且近3日收盘不破，今日收阳涨≥2%并位于MA20上方买入；跌破MA10离场。",
    "tags": ["待实现策略", "P112", "突破回踩", "收盘确认"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p112_volume_breakout_retest_hold_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
