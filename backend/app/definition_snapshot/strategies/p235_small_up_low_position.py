"""低位（60日区间位置≤35%）连续5日小阳（涨幅1%~2.5%且收阳）、5日均量/20日均量在1~1.5倍温和放量、收盘站上MA20且MA20上行时买入；急跌≥3%且量比≥2倍离场。"""
import polars as pl

META = {
    "id": "p235_small_up_low_position",
    "name": "P235 低位碎步小阳",
    "description": "低位（60日区间位置≤35%）连续5日小阳（涨幅1%~2.5%且收阳）、5日均量/20日均量在1~1.5倍温和放量、收盘站上MA20且MA20上行时买入；急跌≥3%且量比≥2倍离场。",
    "tags": ['待实现策略', 'P235', '低位', '小阳', '温和放量'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'change_pct': 0.5, 'uf_p166_small_yang_5': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p235_small_up_low_position_buy"]
EXIT_SIGNALS = ["csg_p235_volume_selloff_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15
TAKE_PROFIT = 0.20
TAKE_PROFIT_MODE = "close"

def filter(df, params):
    return pl.lit(True)
