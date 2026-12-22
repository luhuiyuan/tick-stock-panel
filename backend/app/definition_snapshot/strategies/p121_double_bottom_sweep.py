"""P-121-双顶/双底等高点扫损反转（待实现策略转化）。落地双底假跌破扫SSL后收回做多。"""
import polars as pl

META = {
    "id": "p121_double_bottom_sweep",
    "name": "P121 双底扫损收回",
    "description": "前段13日低点与近7日低点相差≤3%，当日跌破两低点后收盘重新收回两低点上方并收阳买入，跌破MA5止损。",
    "tags": ["待实现策略", "P121", "双底", "扫流动性"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p121_double_bottom_sweep_reclaim_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
