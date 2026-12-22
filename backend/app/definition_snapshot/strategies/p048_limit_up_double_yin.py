"""P-048 涨停双阴模型（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p048_limit_up_double_yin",
    "name": "P048 涨停双阴模型",
    "description": "涨停后连续两根阴线，第一根实体小于第二根且成交量高于第二根，随后放量阳线确认买入。",
    "tags": ["待实现策略", "P-048", "涨停洗盘"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"vol_ratio_5d": 0.6, "change_pct": 0.4},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p048_limit_double_yin_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
