"""P-082-Larry外包线策略（待实现策略转化）。落地其做多腿：外包线收破前低+实体2倍过滤，次日收盘盈利了结。"""
import polars as pl

META = {
    "id": "p082_outside_reversal",
    "name": "P082 外包线反转做多",
    "description": "当日外包线且收盘跌破昨日最低价、实体大于前K实体2倍时买入，收盘盈利0.1%以上止盈，跌破入场外包线低点下方ATR止损的目标由固定止损近似。",
    "tags": ["待实现策略", "P082", "外包线", "反转"],
    "asset_types": ["stock", "etf"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p082_outside_reversal_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.07
TAKE_PROFIT = 0.001
TAKE_PROFIT_MODE = "close"
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
