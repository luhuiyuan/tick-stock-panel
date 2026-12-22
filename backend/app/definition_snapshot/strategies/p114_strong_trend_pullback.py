"""P-114-北京炒家短线五步法（待实现策略转化）。日线代理：强趋势缩量回踩10日线不破收阳低吸。"""
import polars as pl

META = {
    "id": "p114_strong_trend_pullback",
    "name": "P114 强趋势缩量回踩",
    "description": "股价在向上的20日线上方、近10日出现涨停或涨幅≥7%大阳，缩量回踩10日线不破并收阳时买入，最长持有1个交易日，跌破MA5止损。",
    "tags": ["待实现策略", "P114", "低吸", "回踩"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p114_strong_trend_shrink_pullback_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 1


def filter(df, params):
    return pl.lit(True)
