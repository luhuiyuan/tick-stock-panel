"""20日高点与20日低点均高于各自前20日（更高高点+更高低点），MA20>MA60且收盘站上MA60，回踩MA20上方2%支撑带且收盘不破MA20、收阳时买入；跌破MA20离场。"""
import polars as pl

META = {
    "id": "p251_uptrend_support_pullback",
    "name": "P251 上涨趋势回踩支撑",
    "description": "20日高点与20日低点均高于各自前20日（更高高点+更高低点），MA20>MA60且收盘站上MA60，回踩MA20上方2%支撑带且收盘不破MA20、收阳时买入；跌破MA20离场。",
    "tags": ['待实现策略', 'P251', '趋势', '支撑位', '回调'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'change_pct': 0.5, 'uf_p067_range_position_60': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p251_uptrend_support_pullback_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
