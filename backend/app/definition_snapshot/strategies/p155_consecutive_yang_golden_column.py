"""P155 连阳黄金柱（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p155_consecutive_yang_golden_column",
    "name": "P155 连阳黄金柱",
    "description": "低位或上升初期连续四根阳线，后三根收盘站上首根阳线收盘且量能不超过首根，形成连阳黄金柱时买入；跌破前三日首根阳线高点离场。",
    "tags": ["待实现策略", "P-155", "连阳", "量价"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "momentum_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p155_golden_column_buy"]
EXIT_SIGNALS = ["csg_p155_break_first_yang_high_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
