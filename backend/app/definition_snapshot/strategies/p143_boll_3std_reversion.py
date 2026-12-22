"""P143 布林线3倍标准差回归（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p143_boll_3std_reversion",
    "name": "P143 布林线3倍标准差回归",
    "description": "P143 收盘跌破20日均线减3倍标准差下轨买入，收盘回归下轨上方卖出；仅日线收盘口径，未模拟日内做T。",
    "tags": ['待实现策略', 'P-143', '布林线', '3倍标准差'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p143_below_3std_lower_buy']
EXIT_SIGNALS = ['csg_p143_reclaim_3std_lower_exit']
STOP_LOSS = -0.08
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
