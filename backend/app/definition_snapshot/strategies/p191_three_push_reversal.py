"""P-191-三种高胜率复杂回调模型（待实现策略转化，落地三推衰竭模型）。"""
import polars as pl

META = {
    "id": "p191_three_push_reversal",
    "name": "P191 三推衰竭复杂回调反转",
    "description": "昨日及前两日连续三根阴线逐日创新低、实体逐日缩短且最低价贴近前60日低点3%支撑区，今日看涨吞没前阴线实体时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P191", "复杂回调", "三推衰竭"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p191_three_push_reversal_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
