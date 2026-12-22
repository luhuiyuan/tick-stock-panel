"""P159 三倍分歧量抓主升（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p159_three_vol_divergence",
    "name": "P159 三倍分歧量抓主升",
    "description": "P159 低位5日前出现3倍量阳线，随后4日均量缩至分歧日一半以下且不破其低点，企稳阳线突破前日高点买入；跌破分歧日低点离场。",
    "tags": ['待实现策略', 'P-159', '三倍量', '分歧量'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p159_three_vol_divergence_buy']
EXIT_SIGNALS = ['csg_p159_break_event_low_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
