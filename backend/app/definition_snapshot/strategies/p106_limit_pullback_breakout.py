"""P106 涨停回调缩量放量突围（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p106_limit_pullback_breakout",
    "name": "P106 涨停回调缩量放量突围",
    "description": "P106 涨停后回调缩量至20日均量一半以下、支撑不破且不再缩量，放量阳线站回MA20并突破前日高点买入；跌破MA20离场。",
    "tags": ['待实现策略', 'P-106', '涨停回调', '放量突围'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p106_limit_pullback_breakout_buy']
EXIT_SIGNALS = ['csg_p005_break_ma20_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
