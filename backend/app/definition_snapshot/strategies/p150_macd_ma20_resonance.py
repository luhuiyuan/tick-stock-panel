"""P-150 MACD与20日线共振四盘面（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p150_macd_ma20_resonance",
    "name": "P150 MACD与MA20共振",
    "description": "MA20向上、回踩MA20收盘不破，MACD零轴上方金叉且红柱放大、量能温和放大时买入；MACD死叉且跌破MA20离场。",
    "tags": ["待实现策略", "P-150", "MACD", "MA20"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p022_hist_delta_1d": 0.5, "uf_p150_ma20_slope_1d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p150_macd_ma20_resonance_buy"]
EXIT_SIGNALS = ["csg_p150_macd_ma20_resonance_exit"]
STOP_LOSS = -0.07
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
