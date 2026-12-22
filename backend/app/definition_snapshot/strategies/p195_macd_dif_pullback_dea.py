"""P-195-MACD数学原理与三个用法（待实现策略转化）。落地用法三：DIF回踩DEA不跌破。"""
import polars as pl

META = {
    "id": "p195_macd_dif_pullback_dea",
    "name": "P195 MACD水上DIF回踩DEA不破",
    "description": "MACD DIF、DEA均在零轴上方且DIF>DEA，5日前DIF-DEA相对差值≥15%，今日收窄至≤5%但仍为正（DIF回踩DEA不跌破），价格在多头均线结构上方收阳买入；跌破MA10离场。",
    "tags": ["待实现策略", "P195", "MACD", "回踩"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p195_water_above_dif_pullback_dea_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
