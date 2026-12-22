"""P270 缩倍量模型（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p270_half_volume_model",
    "name": "P270 缩倍量模型",
    "description": "覆盖两种模型：爆量阴后缩倍量阳不破低点再放量反包买入；放量阳后缩倍量阴不破放量阳底部买入；跌破前一日最低价离场。",
    "tags": ["待实现策略", "P-270", "缩倍量", "量价模型"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p270_volume_yin_reverse_buy", "csg_p270_volume_yang_shrink_yin_buy"]
EXIT_SIGNALS = ["csg_p270_break_prev_low_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
