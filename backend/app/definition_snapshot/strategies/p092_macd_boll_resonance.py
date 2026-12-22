"""P-092 MACD布林带共振波段（试点转化）。"""
import polars as pl

META = {
    "id": "p092_macd_boll_resonance",
    "name": "P092 MACD布林带共振",
    "description": "近5日MACD金叉且双线站上零轴，同时价格上穿MA20中轨入场；MACD死叉且跌破中轨离场。",
    "tags": ["试点转化", "P-092", "MACD", "BOLL"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p092_macd_boll_resonance_buy"]
EXIT_SIGNALS = ["csg_p092_macd_boll_resonance_exit"]
STOP_LOSS = -0.07
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
