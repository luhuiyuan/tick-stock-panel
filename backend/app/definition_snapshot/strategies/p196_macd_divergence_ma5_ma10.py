"""P196 MACD柱前大后小背离配均线确认（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p196_macd_divergence_ma5_ma10",
    "name": "P196 MACD柱前大后小背离配均线确认",
    "description": "近10日出现价格新低但MACD绿柱前大后小的底背离，5日均线上穿10日均线确认买入；近10日出现顶背离且5日均线下穿10日均线离场。",
    "tags": ["待实现策略", "P-196", "MACD背离", "均线交叉"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p196_macd_div_ma_golden_buy"]
EXIT_SIGNALS = ["csg_p196_macd_div_ma_dead_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
