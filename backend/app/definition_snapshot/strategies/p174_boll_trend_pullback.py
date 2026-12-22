"""P-174 布林带黄金三句口诀（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p174_boll_trend_pullback",
    "name": "P174 布林三线齐上回踩中轨",
    "description": "布林上中下轨同步向上、价格回踩中轨企稳时买入，跌破中轨离场。",
    "tags": ["待实现策略", "P-174", "BOLL"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p150_ma20_slope_1d": 0.5, "uf_p174_upper_slope_1d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p174_boll_bull_pullback_buy"]
EXIT_SIGNALS = ["csg_p005_break_ma20_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
