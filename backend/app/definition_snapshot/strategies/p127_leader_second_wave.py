"""P-127-龙头二波量价法（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p127_leader_second_wave",
    "name": "P127 龙头二波量价法",
    "description": "涨停断板前后三日均放巨量（相对前5日均量≥2倍），次日回踩MA5不破，再下日收涨≥5%的阳线买入；跌破MA5离场。",
    "tags": ["待实现策略", "P127", "龙头二波"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p127_leader_second_wave_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
