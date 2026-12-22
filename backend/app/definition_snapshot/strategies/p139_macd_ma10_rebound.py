"""P-139 MACD零上金叉与十日线共振（待实现策略转化，采用标准MACD 12/26/9）。"""
import polars as pl

META = {
    "id": "p139_macd_ma10_rebound",
    "name": "P139 MACD与MA10共振",
    "description": "MACD双线在零轴上方金叉且价格站稳向上的MA10时买入；死叉且跌破MA10离场。",
    "tags": ["待实现策略", "P-139", "MACD", "MA10"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p139_ma10_slope_1d": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p139_macd_ma10_buy"]
EXIT_SIGNALS = ["csg_p139_macd_dead_below_ma10_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
