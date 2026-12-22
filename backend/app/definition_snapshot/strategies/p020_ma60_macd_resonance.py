"""P-020 60日线MACD战法（试点转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p020_ma60_macd_resonance",
    "name": "P020 60日线MACD水上二次起爆",
    "description": "收盘站上MA60且MACD双线零轴上方金叉，温和放量阳线确认；连续两日跌破MA60退出。",
    "tags": ["试点转化", "P-020", "MA60", "MACD"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p020_water_resonance_buy"]
EXIT_SIGNALS = ["csg_p020_break_ma60_exit"]
STOP_LOSS = -0.07
MAX_HOLD_DAYS = 20


def filter(df, params):
    # 入场/过滤条件已由信号库表达；这里不再重复实现指标或条件
    return pl.lit(True)
