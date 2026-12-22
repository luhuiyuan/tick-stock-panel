"""P043 MACD加BBI共振（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p043_macd_bbi_resonance",
    "name": "P043 MACD加BBI共振",
    "description": "快MACD(5,10)金叉且BBI位于慢线上方并向上时买入；快MACD死叉或BBI转弱时离场。",
    "tags": ["待实现策略", "P-043", "MACD", "BBI"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p043_bbi_slope_1d": 0.5, "change_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p043_macd_bbi_buy"]
EXIT_SIGNALS = ["csg_p043_macd_bbi_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
