"""P126 连阳回调双阴阳包阴（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p126_double_yin_engulf",
    "name": "P126 连阳回调双阴阳包阴",
    "description": "P126 三连阳后连续双阴缩量、第二阴换手率5%-10%，放量阳线收盘吞没第二阴最高价买入；跌破MA10离场。",
    "tags": ['待实现策略', 'P-126', '双阴', '阳包阴'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p126_double_yin_engulf_buy']
EXIT_SIGNALS = ['csg_p236_break_ma10_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
