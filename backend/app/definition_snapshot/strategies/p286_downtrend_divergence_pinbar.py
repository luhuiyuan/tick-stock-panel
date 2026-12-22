"""60日新低但MACD DIF高于60日前（底背驰代理），当日出现下影≥2倍实体且≥收盘2%的Pinbar并收阳时买入；跌破最近Pinbar最低价离场。"""
import polars as pl

META = {
    "id": "p286_downtrend_divergence_pinbar",
    "name": "P286 下跌趋势底背驰探底针",
    "description": "60日新低但MACD DIF高于60日前（底背驰代理），当日出现下影≥2倍实体且≥收盘2%的Pinbar并收阳时买入；跌破最近Pinbar最低价离场。",
    "tags": ['待实现策略', 'P286', '下跌趋势', '底背驰', 'Pinbar'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'uf_p286_bottom_divergence_60': 0.5, 'change_pct': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p286_divergence_pinbar_buy"]
EXIT_SIGNALS = ["csg_p286_pinbar_low_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
