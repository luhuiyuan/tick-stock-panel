"""P-307-千盘试炼294：抄底攻击性三步曲（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p307_core_support_breakout_pullback",
    "name": "P307 核心支撑突破回踩MACD金叉",
    "description": "近1~10日出现放量突破前20日高点，今日回踩MA20不破且缩量，MACD在零轴上方金叉并收阳买入；跌破MA10离场。",
    "tags": ["待实现策略", "P307", "核心支撑", "回踩", "MACD"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p307_support_pullback_macd_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
