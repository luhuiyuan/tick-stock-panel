"""P014 CCI极值折返与零轴弹簧（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p014_cci_extreme_reversal",
    "name": "P014 CCI极值折返与零轴弹簧",
    "description": "CCI从-100下方回升收阳，或上升趋势中CCI回踩零轴后拐头向上时买入；CCI从+100上方回落时离场。",
    "tags": ["待实现策略", "P-014", "CCI", "指标择时"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "uf_p014_ma20_slope_1d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p014_cci_reversal_buy"]
EXIT_SIGNALS = ["csg_p014_cci_fade_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
