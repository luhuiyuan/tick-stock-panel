"""P311 涨停回调：连阴洗盘模型（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p311_limit_pullback_lian_yin",
    "name": "P311 涨停回调连阴洗盘模型",
    "description": "中低位首板涨停后连续3根阴线、收盘逐级降低、下影线逐日增长、成交量逐日递减且不破首板开盘价，次日双升阳线买入；跌破最后阴线低点离场。",
    "tags": ["待实现策略", "P-311", "涨停回调", "连阴洗盘"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p311_limit_pullback_lian_yin_buy"]
EXIT_SIGNALS = ["csg_p311_break_signal_low_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
