"""P-197-布林带公式原理与三用法（待实现策略转化，落地中轨向上回踩用法）。"""
import polars as pl

META = {
    "id": "p197_boll_mid_trend_pullback",
    "name": "P197 布林中轨向上回踩企稳",
    "description": "布林中轨MA20向上、价格在中轨上方，盘中回踩中轨上方2%关注带但收盘不破中轨并收阳时买入；跌破中轨/MA20离场。",
    "tags": ["待实现策略", "P197", "BOLL", "中轨回踩"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p197_boll_mid_trend_pullback_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
