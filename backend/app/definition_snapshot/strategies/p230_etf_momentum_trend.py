"""P-230-双ETF轮动极简策略（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p230_etf_momentum_trend",
    "name": "P230 ETF双均线动量趋势腿",
    "description": "单ETF趋势腿：收盘站上MA20、MA20向上且20日动量为正买入，收盘跌破MA20离场；双ETF强者比较与轮动由组合层配置。",
    "tags": ["待实现策略", "P230", "ETF轮动"],
    "asset_types": ["etf"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p230_etf_strong_ma20_buy"]
EXIT_SIGNALS = ["csg_p230_etf_below_ma20_exit"]
STOP_LOSS = -0.10
MAX_HOLD_DAYS = 250


def filter(df, params):
    return pl.lit(True)
