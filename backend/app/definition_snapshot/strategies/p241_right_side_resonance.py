"""P-241-左侧选标的右侧订扳机融合体系（待实现策略转化，落地机械右侧部分）。"""
import polars as pl

META = {
    "id": "p241_right_side_resonance",
    "name": "P241 右侧量价时空共振突破",
    "description": "收盘突破前60日高点、成交量≥20日均量2倍、MA5>MA10>MA20>MA60且MA20向上、收阳涨≥3%的右侧共振买入；跌破MA20离场。",
    "tags": ["待实现策略", "P241", "右侧", "共振"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p241_right_side_resonance_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.07
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
