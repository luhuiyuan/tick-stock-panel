"""P201 上升三角形放量突破水平顶买入；跌破MA20离场。"""
import polars as pl

META = {
    "id": "p201_ascending_triangle_breakout",
    "name": "P201 上升三角形突破",
    "description": "近20日顶部在2%内持平且近10日低点高于前10日低点，收盘放量突破水平顶时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P201", "三角形", "上升三角形", "突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "uf_p158_vol_ratio_20": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p201_ascending_triangle_breakout_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
