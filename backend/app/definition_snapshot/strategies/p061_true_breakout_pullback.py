"""3~12日前出现收盘与成交量同步突破前60日高点的真突破，回调后当日放量（≥20日均量1.5倍）且上影占振幅≥60%、上影≥3%的倒垂线时买入；跌破MA20离场。"""
import polars as pl

META = {
    "id": "p061_true_breakout_pullback",
    "name": "P061 金蝉脱壳真假突破",
    "description": "3~12日前出现收盘与成交量同步突破前60日高点的真突破，回调后当日放量（≥20日均量1.5倍）且上影占振幅≥60%、上影≥3%的倒垂线时买入；跌破MA20离场。",
    "tags": ['待实现策略', 'P061', '真突破', '倒垂线', '放量'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'uf_p173_upper_shadow': 0.5, 'uf_p158_vol_ratio_20': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p061_true_breakout_pullback_pinbar_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
