"""P287 N字结构：趋势突破确认三步（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p287_n_structure",
    "name": "P287 N字结构",
    "description": "有效大阳线突破前10日高点，回调不破起涨低点及突破前高，随后阳线放量再启动买入；收盘跌破突破前高支撑离场。",
    "tags": ["待实现策略", "P-287", "N字结构", "突破回踩"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p287_n_structure_buy"]
EXIT_SIGNALS = ["csg_p287_break_support_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
