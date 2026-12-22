"""P216 放量分歧缩量一致与缩量突破（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p216_divergence_to_consensus",
    "name": "P216 放量分歧缩量一致与缩量突破",
    "description": "5日前放量分歧阳线（量比前日≥2、涨幅≥4%），随后4日整理不破其低点，今日缩量至分歧日80%以下并收阳突破整理区高点买入；跌破分歧阳线低点离场。",
    "tags": ["待实现策略", "P-216", "分歧转一致", "缩量突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p216_shrink_breakout_buy"]
EXIT_SIGNALS = ["csg_p216_break_event_low_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
