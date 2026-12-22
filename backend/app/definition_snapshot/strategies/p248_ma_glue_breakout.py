"""P-248-均线系统五大法则（待实现策略转化）。落地法则③：均线粘合后放量大阳突破。"""
import polars as pl

META = {
    "id": "p248_ma_glue_breakout",
    "name": "P248 均线粘合放量大阳突破",
    "description": "5/10/20日均线粘合度≤1%后，当日放量大阳（涨幅≥4%）收盘突破均线粘合区上沿买入，跌破MA5离场。",
    "tags": ["待实现策略", "P248", "均线粘合", "突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p248_ma_glue_volume_breakout_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
