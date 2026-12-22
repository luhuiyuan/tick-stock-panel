"""P-258-主力钓鱼：捅筹试探与四次必破（待实现策略转化）。压力区三次上影试探后放量阳线突破且MACD零轴上金叉。"""
import polars as pl

META = {
    "id": "p258_shakeout_fourth_breakout",
    "name": "P258 四次突破之阳线突破",
    "description": "近10日至少3次上影试探前期压力区未站上，今日收阳涨≥3%并收盘突破压力区，同时MACD零轴上方金叉买入，跌破MA10离场。",
    "tags": ["待实现策略", "P258", "捅筹", "突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p258_fourth_touch_macd_breakout_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
