"""P133 VCP波动率收缩突破（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p133_vcp_contraction_breakout",
    "name": "P133 VCP波动率收缩突破",
    "description": "前期有明显上升趋势，最近45日三段振幅和量能逐步收缩，随后放量大阳线突破45日支点线时买入；跌破最近10日低点离场。",
    "tags": ["待实现策略", "P-133", "VCP", "波动率收缩"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p133_vcp_breakout_buy"]
EXIT_SIGNALS = ["csg_p133_break_contraction_low_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
