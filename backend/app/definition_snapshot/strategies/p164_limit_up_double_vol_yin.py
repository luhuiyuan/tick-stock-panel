"""P-164 首板涨停倍量阴模型（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p164_limit_up_double_vol_yin",
    "name": "P164 首板后倍量阴反包",
    "description": "涨停次日高开低走倍量阴，3日内出现缩量阳线突破倍量阴开盘价时买入；跌破MA10离场。",
    "tags": ["待实现策略", "P-164", "倍量阴", "涨停回调"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"vol_ratio_5d": 0.5, "change_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p164_limit_up_double_vol_yin_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
