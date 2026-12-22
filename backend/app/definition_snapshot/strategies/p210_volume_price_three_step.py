"""P-210-量价抓买点三步法（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p210_volume_price_three_step",
    "name": "P210 量价抓买点三步法",
    "description": "近20日出现下跌趋势中的放量阳止跌异动，昨日缩倍量回踩，今日收阳涨≥3%、放量≥5日均量1.5倍并突破前10日压力线买入；跌破MA10离场。",
    "tags": ["待实现策略", "P210", "量价", "三步法"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p210_volume_price_three_step_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
