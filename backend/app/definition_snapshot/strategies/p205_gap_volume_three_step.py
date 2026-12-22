"""P205 下跌趋势高开爆量异动三步确认（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p205_gap_volume_three_step",
    "name": "P205 下跌趋势高开爆量异动三步确认",
    "description": "下跌趋势低位高开爆量阳线，随后2日不破爆量阳低点且缩量，今日再次放量阳线突破爆量K高点买入；跌破MA20离场。",
    "tags": ["待实现策略", "P-205", "高开爆量", "反转确认"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p205_gap_volume_three_step_buy"]
EXIT_SIGNALS = ["csg_p005_break_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
