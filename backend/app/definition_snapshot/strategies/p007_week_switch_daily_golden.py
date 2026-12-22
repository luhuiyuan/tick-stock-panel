"""P007 周线开关定方向，日线放量金叉执行。"""
import polars as pl
META = {
    "id": "p007_week_switch_daily_golden",
    "name": "P007 周线开关+日线金叉",
    "description": "上一完整交易周均线多头且MA5/MA20向上，日线MA5上穿MA10且成交量不低于前5日均量80%时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P007", "周线过滤", "日线金叉", "跨周期"],
    "asset_types": ["stock"], "timeframes": ["1d"], "params": [],
    "scoring": {"change_pct": 1.0}, "order_by": "score", "descending": True, "limit": 100,
}
REQUIRED_FEATURES = ["uf_mtf_weekly_trend_up", "uf_p007_daily_golden_volume"]
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p007_week_switch_daily_golden_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.08
MAX_HOLD_DAYS = 20

def filter(df, params):
    return pl.lit(True)
