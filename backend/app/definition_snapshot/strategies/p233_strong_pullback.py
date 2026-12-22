"""P-233 强势股缩量回踩5/10日线（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p233_strong_pullback",
    "name": "P233 强势股缩量回踩5/10日线",
    "description": "站稳向上的MA20、近10日有涨幅≥7%大阳线，缩量回调回踩MA5或MA10不破时低吸；跌破MA10离场。",
    "tags": ["待实现策略", "P-233", "短线", "低吸"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p233_max_gain_10d": 0.5, "uf_p150_ma20_slope_1d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p233_pullback_low_absorb_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.03
MAX_HOLD_DAYS = 2


def filter(df, params):
    return pl.lit(True)
