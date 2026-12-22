"""P123 顺大势逆小势回调买入（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p123_trend_pullback_buy",
    "name": "P123 顺大势逆小势回调买入",
    "description": "均线多头且MA20向上，近5日有强劲拉升，随后3日小实体浅回调不破涨幅一半，支撑位放量阳线重新转强时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P-123", "趋势回调", "均线"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "momentum_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p123_trend_pullback_buy"]
EXIT_SIGNALS = ["csg_p005_break_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
