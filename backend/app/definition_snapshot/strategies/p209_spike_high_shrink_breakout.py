"""P-209-量价短线诀（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p209_spike_high_shrink_breakout",
    "name": "P209 爆量高点缩量后突破",
    "description": "近5日出现爆量K（量≥5日均量2倍），随后5日内出现单日量≤5日均量60%的缩量；今日收阳涨≥3%、放量≥5日均量1.5倍并突破最近爆量K最高价买入；跌破MA10离场。",
    "tags": ["待实现策略", "P209", "量价", "爆量高点"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p209_spike_high_shrink_breakout_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
