"""P293 513战法量化验证（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p293_513_model",
    "name": "P293 513战法量化验证",
    "description": "连续5根阳线中出现1根倍量长上影异动阳线，其后3日振幅不超5%、收盘不低于异动线开盘价、成交量小于异动日，末日买入；跌破异动线开盘价离场。",
    "tags": ["待实现策略", "P-293", "513战法", "反例验证"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p293_513_buy"]
EXIT_SIGNALS = ["csg_p293_break_event_open_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
