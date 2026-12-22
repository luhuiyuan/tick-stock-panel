"""P-223-老刘操盘铁律：吸筹反转回踩突围（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p223_absorb_pullback_breakout",
    "name": "P223 吸筹异动回踩金叉突围",
    "description": "近30日出现窄幅缩量平台后20日累计涨幅≥30%的放量异动；昨日缩量回踩MA20不破，今日MA5上穿MA10首次金叉并放量突破前10日压力线买入；跌破MA10离场。",
    "tags": ["待实现策略", "P223", "吸筹", "回踩", "金叉"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p223_absorb_pullback_cross_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
