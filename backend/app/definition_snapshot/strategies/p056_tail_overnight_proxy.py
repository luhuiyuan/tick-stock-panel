"""P-056-尾盘选股六大黄金法则（待实现策略转化，日线代理）。"""
import polars as pl

META = {
    "id": "p056_tail_overnight_proxy",
    "name": "P056 尾盘隔夜套利（日线代理）",
    "description": "日内涨幅3%-5%、换手率5%-10%、量比>1且近20日有涨停或≥7%大阳，尾盘按日线收盘代理买入，争取次日冲高卖出；原文分时均价/次日一字冲高剔除规则因无分钟数据未纳入。",
    "tags": ["待实现策略", "P056", "尾盘套利", "日线代理"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "turnover_rate": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p056_tail_overnight_proxy_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 1


def filter(df, params):
    return pl.lit(True)
