"""P-314 三条均线吃透主升浪（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p314_three_ma_pullback",
    "name": "P314 三条均线主升浪",
    "description": "MA5>MA10>MA20多头排列、MA10向上且回踩MA10收盘不破时买入；连续两日收盘跌破MA20离场。",
    "tags": ["待实现策略", "P-314", "均线多头"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p314_ma_stack_spread": 0.5, "uf_p139_ma10_slope_1d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p314_three_ma_pullback_buy"]
EXIT_SIGNALS = ["csg_p314_break_ma20_two_days"]
STOP_LOSS = -0.08
MAX_HOLD_DAYS = 30


def filter(df, params):
    return pl.lit(True)
