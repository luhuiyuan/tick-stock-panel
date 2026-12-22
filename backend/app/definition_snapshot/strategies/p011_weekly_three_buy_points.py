"""P011/P017 周线防守、三周突破、破阴起爆三类买点；跌破10周线离场。"""
import polars as pl

META = {
    "id": "p011_weekly_three_buy_points",
    "name": "P011 周线三种买点",
    "description": "周线连续4周站稳10周线且量温和放大、实体突破前3周高点且放量30%、或阳线实体反包前周长阴线且量达近期均量3倍时买入；跌破10周线离场。",
    "tags": ["待实现策略", "P011", "P017", "周线", "周线擒牛"],
    "asset_types": ["stock"],
    "timeframes": ["1w"],
    "params": [],
    "scoring": {"change_pct": 1.0},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = [
    "csg_p011_weekly_defend_reclaim_buy",
    "csg_p011_three_week_breakout_buy",
    "csg_p011_bearish_engulf_reversal_buy",
]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.08
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
