"""P-136-马来西亚SnR收盘价支撑阻力（待实现策略转化，日线收盘价代理）。"""
import polars as pl

META = {
    "id": "p136_close_snr_false_break",
    "name": "P136 收盘价SnR假跌破收回",
    "description": "以前10日最低收盘价为支撑，今日盘中最低跌破该支撑但收盘重新站上，且收盘吞噬昨日开盘价买入；跌破MA10离场。",
    "tags": ["待实现策略", "P136", "SnR", "收盘价", "假突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p136_close_snr_false_break_reclaim_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
