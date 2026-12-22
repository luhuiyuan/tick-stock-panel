"""P-304 平均K线+EMA200+StochRSI（试点转化；原文为BTC 1h，本系统按A股日线做多验证）。"""
import polars as pl

META = {
    "id": "p304_ha_ema200_stochrsi",
    "name": "P304 平均K线EMA200趋势",
    "description": "EMA200上方，StochRSI在20下方金叉且平均K线出现饱满无下影突破阳线；跌破EMA200或跟踪止损退出。",
    "tags": ["试点转化", "P-304", "HeikinAshi", "EMA200", "StochRSI"],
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
