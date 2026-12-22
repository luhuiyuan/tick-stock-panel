"""P-319-SMC多周期结构转换策略（待实现策略转化，日线做多镜像代理）。"""
import polars as pl

META = {
    "id": "p319_discount_zone_bos",
    "name": "P319 SMC折价区内部结构突破",
    "description": "日线20日区间回撤深度≥50%进入折价区，收盘站上MA60，且收盘突破此前5日最高价确认内部结构向上突破时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P319", "SMC", "折价区", "BOS"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p319_discount_zone_bos_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
