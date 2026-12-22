"""P026 RSI动能共振框架（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p026_rsi_momentum_resonance",
    "name": "P026 RSI动能共振框架",
    "description": "RSI14位于50上方强势区、回踩50附近后拐头向上且价格站上MA20，今日放量阳线突破前日高点确认买入；RSI跌破50且收盘跌破MA20离场。",
    "tags": ["待实现策略", "P-026", "RSI", "动能共振"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p026_rsi_momentum_buy"]
EXIT_SIGNALS = ["csg_p026_rsi_weak_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
