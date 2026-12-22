"""P069 周线选股、日线择时：周线趋势/量价/压力过滤，日线回踩或放量突破。"""
import polars as pl
META = {
    "id": "p069_weekly_select_daily_timing",
    "name": "P069 周线选股日线择时",
    "description": "上一完整交易周均线多头、量价健康且距60周高点至少5%空间；日线回踩MA20缩量企稳或放量突破前20日高点时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P069", "周线选股", "日线择时", "跨周期"],
    "asset_types": ["stock"], "timeframes": ["1d"], "params": [],
    "scoring": {"change_pct": 1.0}, "order_by": "score", "descending": True, "limit": 100,
}
REQUIRED_FEATURES = [
    "uf_mtf_weekly_trend_up", "uf_mtf_weekly_volume_healthy",
    "uf_mtf_weekly_not_near_resistance", "uf_p069_daily_pullback_confirm",
    "uf_p069_daily_breakout",
]
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = [
    "csg_p069_weekly_select_daily_pullback_buy",
    "csg_p069_weekly_select_daily_breakout_buy",
]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.08
MAX_HOLD_DAYS = 20

def filter(df, params):
    return pl.lit(True)
