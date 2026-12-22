"""P153 趋势票选股公式（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p153_trend_stock_formula",
    "name": "P153 趋势票选股公式",
    "description": "P153 原式复现：近30日MA24>MA72>MA200、近30日涨幅≤70%、收盘在MA24或MA72±5%内，站稳MA5且放量阳线转强买入；跌破MA5离场。",
    "tags": ['待实现策略', 'P-153', '趋势选股', '均线多头'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ['csg_p153_trend_formula_buy']
EXIT_SIGNALS = ['csg_p118_exit_below_ma5']
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
