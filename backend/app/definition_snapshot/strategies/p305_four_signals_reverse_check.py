"""P305 大涨前四个信号量化验证（待实现策略转化，反例验证）。"""
import polars as pl

META = {
    "id": "p305_four_signals_reverse_check",
    "name": "P305 大涨前四个信号量化验证",
    "description": "近20日有涨停、近4日连续阳线、近5日出现向上跳空缺口、当日量≥前20日均量2倍四信号同时成立买入；跌破MA5离场。原文公开回测显示整体偏弱，保留作反例复核。",
    "tags": ["待实现策略", "P-305", "四信号", "反例验证"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p305_four_signals_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
