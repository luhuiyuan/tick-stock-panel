"""P166 拉升前蓄势形态（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p166_accumulation_patterns",
    "name": "P166 拉升前蓄势形态",
    "description": "P166 单阳不破与蚂蚁上树两式：放量大阳后4日不破开盘且量缩至1/3再放量突破；或连续5日小阳沿MA5后放量加速大阳，任一确认买入；跌破MA10离场。",
    "tags": ['待实现策略', 'P-166', '蓄势形态', '单阳不破'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p166_single_yang_no_break_buy', 'csg_p166_ant_climbing_acceleration_buy']
EXIT_SIGNALS = ['csg_p236_break_ma10_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
