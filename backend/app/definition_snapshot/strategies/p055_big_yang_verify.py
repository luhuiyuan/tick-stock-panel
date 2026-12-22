"""P-055 放量大阳线后三天验证（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p055_big_yang_verify",
    "name": "P055 放量大阳线后三天验证",
    "description": "放量大阳线后三日内，回踩大阳线底部缩量或在大阳线中上部缩量横盘确认后买入；跌破MA10离场。",
    "tags": ["待实现策略", "P-055", "大阳线", "确认"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"vol_ratio_5d": 0.5, "change_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p055_big_yang_verify_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
