"""MA20向上、收盘站上MA20，缩量回踩MA20上方2%支撑带、收盘不破MA20且收阳时买入；跌破MA5离场。"""
import polars as pl

META = {
    "id": "p202_ma20_shrink_pullback",
    "name": "P202 均线口诀缩量回踩MA20",
    "description": "MA20向上、收盘站上MA20，缩量回踩MA20上方2%支撑带、收盘不破MA20且收阳时买入；跌破MA5离场。",
    "tags": ['待实现策略', 'P202', '均线', '缩量回踩', 'MA20'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'change_pct': 0.5, 'uf_p093_vol_shrink_5_20': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p202_ma20_shrink_pullback_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
