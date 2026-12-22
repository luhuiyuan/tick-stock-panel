"""P-222-三碰三不碰（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p222_huge_fake_yin_break",
    "name": "P222 巨量假阴线反包",
    "description": "相对低位巨量假阴线（收盘<开盘但>前收、量≥此前5日均量2倍），次日显著缩量至假阴量50%以下，之后放量收盘突破假阴最高价买入；跌破MA10离场。",
    "tags": ["待实现策略", "P222", "假阴线"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p222_huge_fake_yin_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
