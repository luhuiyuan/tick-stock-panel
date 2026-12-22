"""P-083-五步法找底：找、等、验、审、买（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p083_five_step_bottom_confirm",
    "name": "P083 五步法底部结构后放量确认",
    "description": "近30日新低较120日高点跌超30%，近5日不再创新低且近20日出现底部放量上涨异动；随后15日自底部反弹10%-20%、回踩起涨幅度40%-80%且不跌破底部低点，今日放量阳线突破昨日高点确认买入。",
    "tags": ["待实现策略", "P083", "五步法", "底部反转"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p083_five_step_bottom_confirm_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
