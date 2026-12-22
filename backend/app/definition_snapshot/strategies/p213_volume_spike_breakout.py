"""P213 看盘先看量抓爆量调整突破（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p213_volume_spike_breakout",
    "name": "P213 看盘先看量抓爆量调整突破",
    "description": "5日前出现相对前20日均量2倍以上的爆量阳线，随后4日调整不破爆量阳低点，今日放量突破整理区高点买入；跌破爆量阳最低价离场。",
    "tags": ["待实现策略", "P-213", "爆量", "调整突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p213_volume_spike_breakout_buy"]
EXIT_SIGNALS = ["csg_p213_break_event_low_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
