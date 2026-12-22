"""P023 月线看空间、周线看方向、日线回踩企稳买点。"""
import polars as pl
META = {
    "id": "p023_month_week_day_alignment",
    "name": "P023 月周日多周期定位",
    "description": "上一完整月收盘距12月高点至少5%空间，上一完整周均线多头且MA5/MA20向上，日线回踩MA20附近后收阳企稳且缩量买入；跌破MA20离场。",
    "tags": ["待实现策略", "P023", "月周日报", "跨周期", "多周期共振"],
    "asset_types": ["stock"], "timeframes": ["1d"], "params": [],
    "scoring": {"change_pct": 1.0}, "order_by": "score", "descending": True, "limit": 100,
}
REQUIRED_FEATURES = [
    "uf_mtf_monthly_space_open", "uf_mtf_weekly_trend_up",
    "uf_p069_daily_pullback_confirm",
]
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p023_month_week_daily_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.08
MAX_HOLD_DAYS = 20

def filter(df, params):
    return pl.lit(True)
