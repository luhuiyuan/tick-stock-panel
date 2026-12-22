"""P204 涨停不破高后市再突破（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p204_limit_hold_high_breakout",
    "name": "P204 涨停不破高后市再突破",
    "description": "近15日出现涨停，随后缩量横盘且近10日最低价不跌破涨停K线最高价，放量突破10日平台高点买入；跌破涨停高点锚定价离场。",
    "tags": ["待实现策略", "P-204", "涨停", "平台突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p204_limit_hold_high_buy"]
EXIT_SIGNALS = ["csg_p204_break_anchor_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
