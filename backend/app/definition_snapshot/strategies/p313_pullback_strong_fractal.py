"""P-313-千盘试炼296：攻击性三步曲与二级出货（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p313_pullback_strong_fractal",
    "name": "P313 缩量回踩强势分型站稳阴线高点",
    "description": "近1~10日曾放量突破前20日高点，昨日缩量收阴回踩MA20上方，今日收阳涨≥3%、放量≥5日均量1.5倍并收盘站上昨日阴线最高价（强势分型）买入；跌破MA10离场。",
    "tags": ["待实现策略", "P313", "回踩", "强势分型"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p313_pullback_strong_fractal_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
