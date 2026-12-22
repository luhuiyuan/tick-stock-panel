"""P-288-插针三重身份与止损设置（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p288_bottom_pinbar",
    "name": "P288 底部缩量插针低吸",
    "description": "低位（60日位置≤0.3）缩量长下影插针扫破前10日低点后收回买入；跌破MA5离场。",
    "tags": ["待实现策略", "P288", "插针低吸"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p288_bottom_shrink_pinbar_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
