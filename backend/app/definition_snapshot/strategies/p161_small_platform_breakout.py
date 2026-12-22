"""P-161-妖股启动前三种形态（待实现策略转化）。落地形态一：小平台缩量横盘后放量突破。"""
import polars as pl

META = {
    "id": "p161_small_platform_breakout",
    "name": "P161 小平台缩量突破",
    "description": "前期上涨后形成5日窄幅缩量平台且中枢上移，当日放量收阳突破平台高点买入，跌破MA10离场。",
    "tags": ["待实现策略", "P161", "平台突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p161_small_platform_breakout_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
