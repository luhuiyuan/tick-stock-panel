"""P075 涨停倍量阴战法（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p075_limit_up_double_vol_yin",
    "name": "P075 涨停倍量阴战法",
    "description": "首板涨停次日放量倍量阴分歧，分歧后20个交易日内回调不破首板低点，放量阳线突破分歧日高点时买入；跌破MA5离场。",
    "tags": ["待实现策略", "P-075", "涨停回调", "倍量阴"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p075_limit_up_double_vol_yin_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
