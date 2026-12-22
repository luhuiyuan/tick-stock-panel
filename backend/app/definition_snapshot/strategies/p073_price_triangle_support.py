"""P073 价托支撑力度判断（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p073_price_triangle_support",
    "name": "P073 价托支撑确认",
    "description": "近10日MA5上穿MA10、MA10上穿MA20形成三角托举，近8日至少两次回踩MA20不破且缩量，今日放量阳线站上MA5确认买入；跌破MA20离场。",
    "tags": ["待实现策略", "P-073", "价托", "均线支撑"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p073_price_triangle_support_buy"]
EXIT_SIGNALS = ["csg_p005_break_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
