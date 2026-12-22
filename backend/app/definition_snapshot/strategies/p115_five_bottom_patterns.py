"""P115 五个底部买点口诀（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p115_five_bottom_patterns",
    "name": "P115 五个底部买点口诀",
    "description": "P115 底部买点前三式：连跌缩量后倍量阳、低位放量一阳穿5/10/20均线、四均线粘合后一阳带上四线，任一确认买入；跌破MA10离场。",
    "tags": ['待实现策略', 'P-115', '底部买点', '均线粘合'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p115_shrink_down_double_volume_buy', 'csg_p115_one_yang_cross_three_ma_buy', 'csg_p115_ma_converge_one_yang_buy']
EXIT_SIGNALS = ['csg_p236_break_ma10_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
