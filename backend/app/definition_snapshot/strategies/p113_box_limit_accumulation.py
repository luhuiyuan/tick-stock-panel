"""P113 箱体内涨停放量回落吸筹（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p113_box_limit_accumulation",
    "name": "P113 箱体内涨停放量回落吸筹",
    "description": "40日箱体振幅不超过25%，箱体内至少2次出现涨停后次日放量回落吸筹，今日放量阳线突破箱体上沿买入；收盘跌回箱体内离场。",
    "tags": ["待实现策略", "P-113", "箱体吸筹", "放量突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p113_box_absorb_breakout_buy"]
EXIT_SIGNALS = ["csg_p113_fall_inside_box_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
