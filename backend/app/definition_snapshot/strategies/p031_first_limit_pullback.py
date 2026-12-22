"""近20日出现过涨停，收盘相对最近涨停日收盘回撤5%~20%，且处于60日区间低位、当日收阳时买入；浮盈15%止盈，跌破MA20离场。"""
import polars as pl

META = {
    "id": "p031_first_limit_pullback",
    "name": "P031 首次涨停后回调低吸",
    "description": "近20日出现过涨停，收盘相对最近涨停日收盘回撤5%~20%，且处于60日区间低位、当日收阳时买入；浮盈15%止盈，跌破MA20离场。",
    "tags": ['待实现策略', 'P031', '首次涨停', '回调低吸'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'uf_p031_pullback_from_limit_close': 0.5, 'change_pct': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p031_first_limit_pullback_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20
TAKE_PROFIT = 0.15
TAKE_PROFIT_MODE = "close"

def filter(df, params):
    return pl.lit(True)
