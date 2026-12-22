"""P-076 120日线偏离指数轮动（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p076_ma120_bias_rotation",
    "name": "P076 120日线偏离单标的择时",
    "description": "收盘相对MA120偏离≤-20%买入、≥+10%卖出；实现单标的择时版本，多指数先触先买的轮动由组合层配置。",
    "tags": ["待实现策略", "P076", "均线偏离"],
    "asset_types": ["stock", "etf"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p076_bias_below_minus20_buy"]
EXIT_SIGNALS = ["csg_p076_bias_above_10_exit"]
STOP_LOSS = -0.20
MAX_HOLD_DAYS = 500


def filter(df, params):
    return pl.lit(True)
