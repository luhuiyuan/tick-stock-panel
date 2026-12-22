"""MA20>MA60且MA60五日斜率>0，近5日低点抬高，收盘站上MA20并放量（>20日均量）突破前10个完整交易日最高价买入；跌破MA20离场。"""
import polars as pl

META = {
    "id": "p227_trend_breakout_sixstep",
    "name": "P227 趋势向上放量突破前高",
    "description": "MA20>MA60且MA60五日斜率>0，近5日低点抬高，收盘站上MA20并放量（>20日均量）突破前10个完整交易日最高价买入；跌破MA20离场。",
    "tags": ['待实现策略', 'P227', '趋势突破', '放量'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'change_pct': 0.5, 'uf_p158_vol_ratio_20': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p227_trend_breakout_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
