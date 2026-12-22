"""P-203-上涨中继平台三种形态（待实现策略转化）。落地平台一：首板放量后横盘整理再放量突破。"""
import polars as pl

META = {
    "id": "p203_first_board_platform",
    "name": "P203 首板后平台突破",
    "description": "6日前首板放量，随后5日窄幅缩量横盘不破首板日低点，当日放量收阳突破平台高点买入，跌破MA10离场。",
    "tags": ["待实现策略", "P203", "首板", "平台突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p203_first_board_platform_breakout_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
