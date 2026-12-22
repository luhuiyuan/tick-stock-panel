"""P149 MACD背离实战过滤与避坑（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p149_macd_divergence_filtered",
    "name": "P149 MACD背离实战过滤与避坑",
    "description": "价格创新低但MACD绿柱相对前20日最深绿柱明显收缩、柱体位于零轴附近且DIF上穿DEA，今日放量阳线突破前日高点确认买入；DIF下穿DEA离场。",
    "tags": ["待实现策略", "P-149", "MACD背离", "背离过滤"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p149_macd_div_filtered_buy"]
EXIT_SIGNALS = ["csg_p149_macd_dead_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
