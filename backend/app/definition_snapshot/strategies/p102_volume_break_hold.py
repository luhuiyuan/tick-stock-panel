"""P-102 放量突破次日守前高（待实现策略转化；信号与因子由项目定义快照提供）。"""
import polars as pl

META = {
    "id": "p102_volume_break_hold",
    "name": "P102 放量突破次日守前高",
    "description": "前日放量阳线突破前高，次日收盘仍守住前日最高价确认真突破；跌破前日最高价离场。",
    "tags": ["待实现策略", "P-102", "放量突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p102_prev_high_break": 0.6, "vol_ratio_5d": 0.4},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p102_volume_break_hold_buy"]
EXIT_SIGNALS = ["csg_p102_breakout_fail_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
