"""P-282-顺势两条铁律与关键位（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p282_trend_support_hammer",
    "name": "P282 顺势关键位锤子线",
    "description": "多头结构（高低点同步抬升），价格回踩前20日低点上方3%关键支撑带且收盘不破支撑，出现下影≥2倍实体且≥收盘1%的锤子线时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P282", "顺势", "关键位", "锤子线"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p282_trend_support_hammer_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
