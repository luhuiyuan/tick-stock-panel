"""P-156 均线MACD量能三重过滤（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p156_triple_filter_trend",
    "name": "P156 均线MACD量能三重过滤",
    "description": "站上向上的MA60、回踩MA20收盘不破、MACD零上金叉且成交量放大时买入；收盘跌破MA20离场。",
    "tags": ["待实现策略", "P-156", "均线", "MACD", "量能"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p156_ma60_slope_1d": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p156_triple_filter_buy"]
EXIT_SIGNALS = ["csg_p005_break_ma20_exit"]
STOP_LOSS = -0.07
MAX_HOLD_DAYS = 30


def filter(df, params):
    return pl.lit(True)
