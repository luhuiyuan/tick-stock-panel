"""P-315-第一次都是陷阱：只做复杂回调（待实现策略转化，窄幅箱体假突破收回）。"""
import polars as pl

META = {
    "id": "p315_complex_pullback_false_break",
    "name": "P315 复杂回调区间假突破收回",
    "description": "上升趋势中此前10日形成振幅≤8%的窄幅复杂回调区间，今日盘中跌破区间下沿后收盘重新站上下沿并收阳时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P315", "复杂回调", "假突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p315_complex_pullback_false_break_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
