"""P187 反转K线五条件（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p187_reversal_candle_five_conditions",
    "name": "P187 反转K线五条件",
    "description": "信号K止跌、长下影短上影并收于前3日高点之上，次日长实体阳线、短上影且收盘突破信号K高点买入；跌破信号K最低点离场。",
    "tags": ["待实现策略", "P-187", "反转K线", "K线形态"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p187_reversal_candle_buy"]
EXIT_SIGNALS = ["csg_p187_break_signal_low_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
