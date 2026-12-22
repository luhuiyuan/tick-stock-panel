"""P169 趋势线线上回踩低吸（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p169_trend_line_pullback",
    "name": "P169 趋势线线上回踩低吸",
    "description": "P169 近15日有涨停、MA20向上，回踩MA20上方2%内缩量不破，放量阳线反包前日高点买入；跌破MA20离场。",
    "tags": ['待实现策略', 'P-169', '趋势线', '回踩低吸'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p169_trend_line_pullback_buy']
EXIT_SIGNALS = ['csg_p005_break_ma20_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
