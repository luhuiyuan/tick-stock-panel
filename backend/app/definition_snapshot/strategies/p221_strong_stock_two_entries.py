"""P-221-四种强势票（待实现策略转化，落地上升趋势两类介入）。"""
import polars as pl

META = {
    "id": "p221_strong_stock_two_entries",
    "name": "P221 上升趋势缩量回调/放量拉升",
    "description": "近10日高低点同步抬升确认上升趋势；缩量回调至MA5下方出现下影止跌K线，或放量≥5日均量1.5倍收饱满阳线涨≥3%，任一成立买入；跌破MA20离场。",
    "tags": ["待实现策略", "P221", "上升趋势", "强势票", "双买点"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p221_uptrend_shrink_pullback_stop_buy", "csg_p221_uptrend_volume_breakout_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
