"""P131/P265 周线五种主升信号；跌破20周线离场。"""
import polars as pl

META = {
    "id": "p131_weekly_five_signals",
    "name": "P131 周线五个主升信号",
    "description": "周线三星站稳5周线、放量阳站上5周线、突破前4周平台、MA5与MA20同步向上、堆量后缩量回踩5周线，任一命中买入；跌破20周线离场。",
    "tags": ["待实现策略", "P131", "P265", "周线", "主升浪"],
    "asset_types": ["stock"],
    "timeframes": ["1w"],
    "params": [],
    "scoring": {"change_pct": 1.0},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = [
    "csg_p131_three_star_base_buy",
    "csg_p131_break_ma5w_bull_buy",
    "csg_p131_break_4w_platform_buy",
    "csg_p131_ma5_ma20_bull_trend_buy",
    "csg_p131_volume_stack_pullback_buy",
]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.08
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
