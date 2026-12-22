"""P-326-平均K线+EMA200+StochRSI（待实现策略转化；原文与P-304同一策略，复用P-304信号定义）。"""
import polars as pl

META = {
    "id": "p326_ha_ema200_stochrsi",
    "name": "P326 平均K线EMA200趋势（复用P304口径）",
    "description": "与P-326原文及P-304完全同源：EMA200上方，StochRSI在20下方金叉且平均K线出现饱满无下影突破阳线买入；跌破EMA200或跟踪止损退出。信号复用P304既有定义，未重复新增。",
    "tags": ["待实现策略", "P326", "HeikinAshi", "EMA200", "StochRSI"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"momentum_20d": 0.5, "ha_body_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p304_trend_pullback_buy"]
EXIT_SIGNALS = ["csg_p304_below_ema200"]
STOP_LOSS = -0.08
TRAILING_STOP = 0.10
MAX_HOLD_DAYS = 60


def filter(df, params):
    return pl.lit(True)
