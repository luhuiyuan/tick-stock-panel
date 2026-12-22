"""P-236 缩量阴线回踩10日线买阴卖阳（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p236_yin_pullback_ma10",
    "name": "P236 缩量阴线回踩MA10",
    "description": "多头排列、MA10向上且未过度乖离，近期有爆量后缩量阴线回踩MA10不破MA20买入；触及MA5或跌破MA10离场。",
    "tags": ["待实现策略", "P-236", "MA10", "缩量阴线"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p139_ma10_slope_1d": 1.0},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p236_pullback_ma10_buy"]
EXIT_SIGNALS = ["csg_p236_pullback_exit"]
STOP_LOSS = -0.03
MAX_HOLD_DAYS = 2


def filter(df, params):
    return pl.lit(True)
