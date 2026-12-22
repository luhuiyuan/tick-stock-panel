"""P-135-六大主升形态（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p135_long_yin_reversal",
    "name": "P135 长阴反包主升形态",
    "description": "低位光脚长上影大阴线次日被大阳完全反包并创新高（阳线涨幅≥4%）买入；跌破MA5离场。",
    "tags": ["待实现策略", "P135", "长阴反包"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p135_long_yin_reversal_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
