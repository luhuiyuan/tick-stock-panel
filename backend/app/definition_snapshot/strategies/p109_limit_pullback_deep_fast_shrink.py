"""P109 涨停回调深快缩（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p109_limit_pullback_deep_fast_shrink",
    "name": "P109 涨停回调深快缩",
    "description": "涨停后2至5日内回调不破涨停实体半分位、回调缩量至涨停量一半以下，随后放量阳线突破回调高点并站上MA5时买入；跌破MA5离场。",
    "tags": ["待实现策略", "P-109", "涨停回调", "量价"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p109_limit_pullback_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
