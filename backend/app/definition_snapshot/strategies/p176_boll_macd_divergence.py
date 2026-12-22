"""P176 布林带加MACD背离共振（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p176_boll_macd_divergence",
    "name": "P176 布林带加MACD背离共振",
    "description": "P176 价格创20日新低而MACD绿柱较前低谷抬升形成底背离，随后阳线突破MA20中轨且MACD金叉放量确认买入；跌破MA20离场。",
    "tags": ['待实现策略', 'P-176', '布林带', 'MACD背离'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p176_boll_macd_divergence_buy']
EXIT_SIGNALS = ['csg_p005_break_ma20_exit']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
