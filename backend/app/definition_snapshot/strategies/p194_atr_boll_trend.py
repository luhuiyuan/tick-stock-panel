"""P-194-ATR加布林带融合指标（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p194_atr_boll_trend",
    "name": "P194 ATR+布林融合趋势启动",
    "description": "EMA20作中轨、±2×ATR20作上下轨；中轨拐头向上且收盘上穿中轨（黄柱）入场，收盘跌破中轨离场。",
    "tags": ["待实现策略", "P194", "ATR"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p194_yellow_trend_start_buy"]
EXIT_SIGNALS = ["csg_p194_close_below_mid_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
