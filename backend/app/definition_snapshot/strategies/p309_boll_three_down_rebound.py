"""P-309-布林带黄金六句口诀（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p309_boll_three_down_rebound",
    "name": "P309 布林三线齐跌下轨反弹",
    "description": "布林(20,2)三轨同步向下，价格触及下轨并收阳时博反弹买入，收盘回到中轨止盈，跌破环境止损。",
    "tags": ["待实现策略", "P309", "BOLL"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p309_boll_three_down_lower_rebound_buy"]
EXIT_SIGNALS = ["csg_p309_mid_band_take_profit_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
