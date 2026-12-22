"""P-267-涨停回调法（亮哥）（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p267_limit_pullback",
    "name": "P267 涨停回调法（亮哥）",
    "description": "近10日出现首板或二板且无三板以上；回调三日不破MA10，放量且收盘上穿MA5时买入，收盘跌破MA10离场。",
    "tags": ["待实现策略", "P267", "涨停回调"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p267_limit_pullback_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
