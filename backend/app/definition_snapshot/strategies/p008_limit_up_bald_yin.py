"""P-008 涨停回调光头阴战法（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p008_limit_up_bald_yin",
    "name": "P008 涨停后光头阴突破",
    "description": "涨停次日高开≥5%后收光头阴线且阶段高量，后续3日放量突破光头阴最高价买入。",
    "tags": ["待实现策略", "P-008", "光头阴", "涨停回调"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"vol_ratio_5d": 0.5, "change_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p008_limit_up_bald_yin_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
