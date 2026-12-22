"""P218 分歧转一致：分歧线有效期与量价确认（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p218_divergence_line_breakout",
    "name": "P218 分歧转一致分歧线突破",
    "description": "近15日存在放量冲高回落分歧线，今日倍量阳线突破该分歧线最高价确认解决分歧买入；收盘跌破分歧线高点离场。",
    "tags": ["待实现策略", "P-218", "分歧转一致", "分歧线"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p218_divergence_resolve_buy"]
EXIT_SIGNALS = ["csg_p218_fall_below_divergence_line_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
