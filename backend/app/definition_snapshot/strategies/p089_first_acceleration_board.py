"""P-089-龙头加速板承接逻辑（待实现策略转化）。日线代理：分歧放量后首次高开加速涨停买入。"""
import polars as pl

META = {
    "id": "p089_first_acceleration_board",
    "name": "P089 分歧后首次加速板",
    "description": "昨日放量分歧，前两日未连续涨停，今日高开并封涨停视为首次加速板买入，最长持有1个交易日，跌破MA5止损。",
    "tags": ["待实现策略", "P089", "加速板", "涨停"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p089_first_acceleration_limit_up_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 1


def filter(df, params):
    return pl.lit(True)
