"""P-284-推损止盈：BMS移动止损法（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p284_bull_engulf_bms",
    "name": "P284 看涨吞没BMS移动止损",
    "description": "多头结构且价格在MA20/MA60上方，出现看涨吞没阳线时入场；跌破MA20离场，采用移动止损近似BMS推损。",
    "tags": ["待实现策略", "P284", "BMS", "看涨吞没", "移动止损"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p284_bull_engulf_bms_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
TRAILING_STOP = 0.10
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
