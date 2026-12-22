"""P-181-MACD红绿柱极值定顶底（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p181_macd_hist_extreme",
    "name": "P181 MACD红绿柱极值突破",
    "description": "以近20日最长绿柱（最小MACD柱）对应K线最高价为底部买点线，绿柱开始收缩且收盘突破该线买入；以近20日最长红柱（最大MACD柱）对应K线最低价为顶部防守线，收盘跌破该线离场。",
    "tags": ["待实现策略", "P181", "MACD", "极值"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p181_green_extreme_breakout_buy"]
EXIT_SIGNALS = ["csg_p181_red_extreme_breakdown_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
