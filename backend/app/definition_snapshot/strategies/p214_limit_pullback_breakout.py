"""P-214-不后悔卖出法（待实现策略转化，落地文中标准涨停回调买入形态与规则化离场）。"""
import polars as pl

META = {
    "id": "p214_limit_pullback_breakout",
    "name": "P214 涨停后缩量回调再放量突破",
    "description": "8~15日前出现涨停，此后7日回调不破涨停实体半分位且缩量，今日放量收阳突破近7日回调高点并涨幅≥3%买入；跌破MA20或止损 -5%离场，移动止损8%、最长持有10日。",
    "tags": ["待实现策略", "P214", "涨停回调", "移动止盈"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p214_limit_pullback_breakout_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
TRAILING_STOP = 0.08
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
