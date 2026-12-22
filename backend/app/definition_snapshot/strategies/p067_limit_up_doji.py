"""P-067 涨停十字星三硬标准（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p067_limit_up_doji",
    "name": "P067 涨停十字星三硬标准",
    "description": "低位放量涨停次日缩量十字星，且不跌破涨停实体半分位时买入。",
    "tags": ["待实现策略", "P-067", "涨停中继", "十字星"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"vol_ratio_5d": 0.5, "change_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p067_limit_up_doji_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
