"""P-160-量价异动与通达信指标（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p160_volume_shrink_rise",
    "name": "P160 量价异动缩量上涨",
    "description": "均线金三角且多头排列，同时满足缩量上涨、当日量缩至10日最大量一半以下、最高价创20日新高时买入；收盘跌破MA10离场。",
    "tags": ["待实现策略", "P160", "量价异动"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p160_volume_shrink_rise_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
