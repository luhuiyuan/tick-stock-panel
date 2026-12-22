"""P016 均线多头与空头排列顺势框架（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p016_ma_bull_pullback",
    "name": "P016 均线多头排列回踩MA20",
    "description": "MA5>MA10>MA20>EMA200、MA60向上形成多头排列，价格回踩MA20附近缩量且MA20向上，放量阳线收复前日高点确认买入；跌破MA20离场。",
    "tags": ["待实现策略", "P-016", "均线多头", "回踩MA20"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p016_bull_pullback_buy"]
EXIT_SIGNALS = ["csg_p005_break_ma20_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
