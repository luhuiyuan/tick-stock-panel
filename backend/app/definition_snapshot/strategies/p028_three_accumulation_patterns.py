"""P028 三大低位抢筹形态（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p028_three_accumulation_patterns",
    "name": "P028 三大低位抢筹形态",
    "description": "低位堆量回踩后再放量、低位砸盘缩量企稳后放量反包、低位高开守缺口后放量突破三类确认买点任一成立买入；跌破3日前低点离场。",
    "tags": ["待实现策略", "P-028", "低位抢筹", "堆量"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = [
    "csg_p028_low_stack_volume_buy",
    "csg_p028_selloff_absorb_buy",
    "csg_p028_low_gap_absorb_buy",
]
EXIT_SIGNALS = ["csg_p028_break_event_low_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
