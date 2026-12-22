"""收盘连续站上布林中轨、中轨乖离率≤10%、布林带宽较前一日扩大时买入；跌破中轨或中轨乖离率>10%离场。"""
import polars as pl

META = {
    "id": "p179_boll_three_avoid",
    "name": "P179 布林带三不碰过滤",
    "description": "收盘连续站上布林中轨、中轨乖离率≤10%、布林带宽较前一日扩大时买入；跌破中轨或中轨乖离率>10%离场。",
    "tags": ['待实现策略', 'P179', '布林带', '三不碰', '中轨'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'uf_p179_bias_mid': 0.5, 'change_pct': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p179_boll_mid_uptrend_buy"]
EXIT_SIGNALS = ["csg_p179_mid_break_exit", "csg_p179_bias_over_10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
