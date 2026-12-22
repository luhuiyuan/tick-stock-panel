"""P-024 RSI四区间交易法（试点转化）。"""
import polars as pl

META = {
    "id": "p024_rsi7_zone_reversal",
    "name": "P024 RSI7四区间反转",
    "description": "RSI(7)从20下方重新突破确认转强入场，高位拐头跌破80离场。",
    "tags": ["试点转化", "P-024", "RSI7"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"rsi_7": 1.0},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p024_rsi_reclaim_20"]
EXIT_SIGNALS = ["csg_p024_rsi_fall_below_80"]
STOP_LOSS = -0.08
MAX_HOLD_DAYS = 30


def filter(df, params):
    return pl.lit(True)
