"""P154 六条短线操作口诀（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p154_short_term_ma_rules",
    "name": "P154 六条短线操作口诀",
    "description": "P154 20日线上方且MA20>MA60多头向上，途中缩量阴回踩，次日放量阳线收复前日高点并站上MA5买入；跌破MA20离场。",
    "tags": ['待实现策略', 'P-154', '均线纪律', '缩量阴'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p154_above_ma20_shrink_yin_buy']
EXIT_SIGNALS = ['csg_p005_break_ma20_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
