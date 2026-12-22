"""P-013-支撑阻力群体心理与流动性猎杀（待实现策略转化，日线支撑带假破收回）。"""
import polars as pl

META = {
    "id": "p013_liquidity_sweep_reclaim",
    "name": "P013 支撑带流动性猎杀收回",
    "description": "前60日最低价为支撑，支撑带下沿为低点下方3%；前一日缩量≤5日均量80%，今日盘中跌破支撑带下沿但收盘重新站上支撑并收阳、成交量≥5日均量1.2倍时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P013", "支撑阻力", "流动性猎杀", "假突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p013_liquidity_sweep_reclaim_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
