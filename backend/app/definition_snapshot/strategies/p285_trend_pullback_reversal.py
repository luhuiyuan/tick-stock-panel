"""P-285-只选择顺势回调（待实现策略转化）。多头趋势回踩MA20企稳并出现看涨吞没或锤子线买入。"""
import polars as pl

META = {
    "id": "p285_trend_pullback_reversal",
    "name": "P285 顺势回调反转K",
    "description": "MA20在MA60上方且MA20向上，价格回踩MA20不破并出现看涨吞没或锤子线时买入，收盘跌破MA20离场。",
    "tags": ["待实现策略", "P285", "顺势", "回调"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p285_trend_pullback_reversal_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
