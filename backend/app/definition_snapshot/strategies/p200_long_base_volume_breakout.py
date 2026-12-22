"""P-200-庄家拉升第一波特征（待实现策略转化，周量日线代理）。"""
import polars as pl

META = {
    "id": "p200_long_base_volume_breakout",
    "name": "P200 长期横盘底部放量突破",
    "description": "此前120日箱体振幅≤30%的长期横盘，近5日成交量≥前5周周均量5倍，今日收阳涨≥5%、站上MA20并突破前120日最高价买入；跌破MA10离场。",
    "tags": ["待实现策略", "P200", "长期横盘", "放量突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p200_long_base_volume_breakout_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
