"""P-324-顶部到底部分析：多周期市场结构（待实现策略转化，日线多头结构代理）。"""
import polars as pl

META = {
    "id": "p324_structure_pullback_reversal",
    "name": "P324 日线HH+HL结构回踩反转",
    "description": "近10日高低点同步抬升形成HH+HL多头结构，MA20>MA60，价格回踩MA20上方2%关注区且收盘守住MA20并收实体饱满阳线时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P324", "市场结构", "HHHL", "回踩"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p324_structure_pullback_reversal_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
