"""P163 单板回踩主升模型（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p163_single_limit_pullback_main_rise",
    "name": "P163 单板回踩主升模型",
    "description": "底部单板涨停后次日放量长上影冲高回落，随后5日缩量至放量日50%以下且不破首板开盘价，放量阳线突破放量日高点且量小于左侧放量买入；跌破MA10离场。",
    "tags": ["待实现策略", "P-163", "单板", "回踩洗盘"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p163_single_limit_main_rise_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
