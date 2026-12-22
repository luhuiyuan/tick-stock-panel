"""P207 低位爆量大阳试盘与缩量涨反证（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p207_low_volume_yang_test",
    "name": "P207 低位爆量大阳试盘与缩量涨反证",
    "description": "距60日低点累计涨幅不超过30%时出现爆量大阳，次日缩量阳线不破前低且收盘走强确认买入；跌破爆量阳最低价离场。",
    "tags": ["待实现策略", "P-207", "低位爆量", "缩量涨"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p207_low_volume_test_buy"]
EXIT_SIGNALS = ["csg_p207_break_event_low_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
