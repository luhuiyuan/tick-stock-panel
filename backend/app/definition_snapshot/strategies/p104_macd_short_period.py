"""P-104-MACD参数按周期设置（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p104_macd_short_period",
    "name": "P104 MACD短线参数(6,13,5)",
    "description": "短线参数6/13/5：EMA6上穿EMA13、MACD红柱刚冒头且较前日放量时买入，EMA6下穿EMA13死叉离场。",
    "tags": ["待实现策略", "P104", "MACD"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p104_macd_fast_golden_cross_buy"]
EXIT_SIGNALS = ["csg_p104_macd_fast_death_cross_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
