"""P-036-支撑压力正T反T框架（待实现策略转化，落地支撑区正T低吸腿）。"""
import polars as pl

META = {
    "id": "p036_support_zone_shrink_reclaim",
    "name": "P036 支撑带缩量止跌低吸",
    "description": "近60日至少2次触及前60日低点3%区间形成支撑带，今日最低进入支撑带上沿2%内但收盘不破支撑，且缩量收阳止跌买入；反弹3%止盈，跌破MA10或止损 -5%离场。",
    "tags": ["待实现策略", "P036", "支撑压力", "低吸"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p036_support_zone_shrink_reclaim_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10
TAKE_PROFIT = 0.03
TAKE_PROFIT_MODE = "close"


def filter(df, params):
    return pl.lit(True)
