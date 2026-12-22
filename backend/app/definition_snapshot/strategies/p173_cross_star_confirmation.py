"""P173 十字星看位置等确认（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p173_cross_star_confirmation",
    "name": "P173 十字星看位置等确认",
    "description": "P173 低位十字星（实体≤前收1%、上下影≥前收1%），次日放量阳线收盘吞没十字星上影线并收阳确认买入；跌破MA5离场。",
    "tags": ['待实现策略', 'P-173', '十字星', '次日确认'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p173_cross_star_confirmed_buy']
EXIT_SIGNALS = ['csg_p118_exit_below_ma5']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
