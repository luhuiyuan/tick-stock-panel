"""P-249-K线动能三维识别趋势（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p249_momentum_trend_breakout",
    "name": "P249 动能三维趋势突破",
    "description": "MA20十日斜率≥3%且MA20>MA60，近10日至少2根强趋势阳线（实体≥3%、实体占振幅≥60%）且至少1个看涨FVG，今日实体饱满并突破前10日平台高点时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P249", "K线动能", "斜率", "FVG"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p249_momentum_trend_breakout_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
