"""P158 圆弧底双碗确认（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p158_arc_bottom_double_bowl",
    "name": "P158 圆弧底双碗确认",
    "description": "45日价格形成足够深度圆弧底且MA20转升，收盘站上碗口同时成交量接近全碗最大并明显放量买入；收盘跌回碗口内离场。",
    "tags": ["待实现策略", "P-158", "圆弧底", "量价形态"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p158_arc_bottom_breakout_buy"]
EXIT_SIGNALS = ["csg_p158_fall_inside_bowl_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
