"""P-178 布林带加KDJ短线共振（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p178_boll_kdj_resonance",
    "name": "P178 布林带KDJ短线共振",
    "description": "KDJ低位金叉、收盘上穿MA20且MA20抬升时买入；KDJ死叉且跌破MA20离场。",
    "tags": ["待实现策略", "P-178", "BOLL", "KDJ"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p150_ma20_slope_1d": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p178_boll_kdj_buy"]
EXIT_SIGNALS = ["csg_p178_boll_kdj_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
