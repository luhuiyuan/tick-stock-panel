"""P111 涨停后真阳假阴天量阴（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p111_false_yin_volume_buy",
    "name": "P111 涨停后真阳假阴天量阴",
    "description": "首板涨停非一字且高开不超5%，次日高开低走假阴真阳、成交量显著大于涨停日，第三日低开收复阴线实体底部买入。",
    "tags": ["待实现策略", "P-111", "涨停洗盘", "假阴真阳"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p111_false_yin_buy"]
EXIT_SIGNALS = ["csg_p111_break_ma5_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
