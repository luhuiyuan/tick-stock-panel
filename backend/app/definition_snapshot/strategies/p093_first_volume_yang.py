"""P093 缩量止跌后首根放量阳线（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p093_first_volume_yang",
    "name": "P093 缩量止跌后首根放量阳线",
    "description": "P093 量比口诀四：连续低量且股价不再创新低后，首根放量阳线突破前日高点买入；跌破MA5离场。",
    "tags": ['待实现策略', 'P-093', '量比', '首根放量阳'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p093_first_volume_yang_buy']
EXIT_SIGNALS = ['csg_p118_exit_below_ma5']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
