"""P-215-买阴买阳取决于势和位（待实现策略转化）。落地上升趋势初期缩量阴线回踩低吸。"""
import polars as pl

META = {
    "id": "p215_uptrend_shrink_yin",
    "name": "P215 上升趋势缩量阴线低吸",
    "description": "MA20在MA60上方且向上、近60日涨幅≤40%的上升趋势初期，缩量回踩MA20不破并收阴时买入，收盘跌破MA20离场。",
    "tags": ["待实现策略", "P215", "缩量阴线", "低吸"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p215_uptrend_shrink_yin_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
