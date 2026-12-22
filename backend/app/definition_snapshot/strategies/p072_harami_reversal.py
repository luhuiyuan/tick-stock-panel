"""P072 孕线擒牛术（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p072_harami_reversal",
    "name": "P072 孕线擒牛术",
    "description": "20日明显回撤后出现长阴线，次日小实体孕线完全包含于长阴实体，随后放量阳线突破长阴开盘价买入；跌破MA10离场。",
    "tags": ["待实现策略", "P-072", "孕线", "底部反转"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p072_harami_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
