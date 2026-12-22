"""P108 量比区间低吸高抛（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p108_volume_ratio_rules",
    "name": "P108 量比区间低吸高抛",
    "description": "P108 量比区间口诀：低位60日位置≤0.35且日量比≥5的巨量阳线买入；高位60日位置≥0.8且日量比≥5离场，或跌破MA20离场。",
    "tags": ['待实现策略', 'P-108', '量比', '巨量'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p108_low_position_big_volume_buy']
EXIT_SIGNALS = ['csg_p108_high_position_big_volume_exit', 'csg_p005_break_ma20_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
