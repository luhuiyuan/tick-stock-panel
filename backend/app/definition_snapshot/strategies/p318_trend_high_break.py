"""P-318-Tony趋势交易系统（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p318_trend_high_break",
    "name": "P318 Tony趋势突破系统",
    "description": "收盘站上MA20且向上突破此前20日最高价时买入，收盘跌破MA20离场；单标的多头版本。",
    "tags": ["待实现策略", "P318", "趋势突破"],
    "asset_types": ["stock", "etf"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p318_trend_breakout_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 30


def filter(df, params):
    return pl.lit(True)
