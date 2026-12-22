"""P148 新高后上升阴线回踩（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p148_new_high_pullback",
    "name": "P148 新高后上升阴线回踩",
    "description": "P148 近10日创250日新高且站上120日线后收阴，阴线守住MA5与MA10且未放天量买入；跌破MA5离场，止损-2%。",
    "tags": ['待实现策略', 'P-148', '新高法', '上升阴线'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p148_new_high_pullback_buy']
EXIT_SIGNALS = ['csg_p118_exit_below_ma5']
STOP_LOSS = -0.02
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
