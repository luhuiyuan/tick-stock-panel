"""P-029-ETF轮动替代个股判断（待实现策略转化，单标的趋势持有代理）。"""
import polars as pl

META = {
    "id": "p029_etf_momentum_rotation",
    "name": "P029 ETF走强趋势持有",
    "description": "ETF近20日累计收益为正、收盘站上MA20、MA20>MA60且MA20向上时买入持有；跌破MA20离场，止损 -5%、最长持有20日；横截面轮动排序未在单标的策略中表达。",
    "tags": ["待实现策略", "P029", "ETF", "趋势"],
    "asset_types": ["etf"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p029_etf_momentum_hold_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
