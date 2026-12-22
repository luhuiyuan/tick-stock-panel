"""P-263-破解大阳止损陷阱（待实现策略转化）。大阳后爆量小阴，次日上破阴线上沿买入。"""
import polars as pl

META = {
    "id": "p263_big_yang_yin_breakout",
    "name": "P263 大阳后爆量小阴上破",
    "description": "前2日涨幅≥5%大阳，次日缩体小阴且量比≥2，今日收阳并上破阴线最高价时买入，跌破MA5离场。",
    "tags": ["待实现策略", "P263", "量价"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p263_big_yang_volume_yin_breakout_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
