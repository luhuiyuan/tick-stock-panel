"""相对250日最高价回撤≥50%后出现阳线时买入；相对250日最低价反弹≥50%时离场。"""
import polars as pl

META = {
    "id": "p302_gann_50pct_reversion",
    "name": "P302 江恩50%涨跌回归",
    "description": "相对250日最高价回撤≥50%后出现阳线时买入；相对250日最低价反弹≥50%时离场。",
    "tags": ['待实现策略', 'P302', '江恩', '超跌', '50%'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'uf_p302_drawdown_250': 0.5, 'change_pct': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p302_deep_drawdown_rebound_buy"]
EXIT_SIGNALS = ["csg_p302_rebound_50_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 60


def filter(df, params):
    return pl.lit(True)
