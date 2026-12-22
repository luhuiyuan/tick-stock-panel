"""P053 低位爆量涨停邀约（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p053_low_volume_limit_invite",
    "name": "P053 低位爆量涨停邀约首日",
    "description": "低位20日跌幅≥10%后首根倍量中大阳线，阳线站上MA5且突破前日高点买入；跌破MA5离场。仅复现日线首日信号，未纳入市值与盘口封板特征。",
    "tags": ["待实现策略", "P-053", "低位爆量", "主力行为"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p053_low_volume_limit_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
