"""P-231 牛熊线缩量回踩反包（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p231_bull_bear_line_reversal",
    "name": "P231 牛熊线缩量回踩反包",
    "description": "股价站上向上的250日牛熊线，前一日缩量回踩MA20不破，今日放量阳线反包时买入；跌破牛熊线离场。",
    "tags": ["待实现策略", "P-231", "牛熊线", "反包"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p231_ma250_slope_1d": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p231_bull_bear_line_reversal_buy"]
EXIT_SIGNALS = ["csg_p231_break_ma250_exit"]
STOP_LOSS = -0.08
MAX_HOLD_DAYS = 30


def filter(df, params):
    return pl.lit(True)
