"""P-189 KDJ超短金叉加十日均线（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p189_kdj_ma10_reversal",
    "name": "P189 KDJ超短金叉加MA10",
    "description": "KDJ超卖区低位金叉且收盘站上MA10买入；KDJ高位死叉且跌破MA10离场。",
    "tags": ["待实现策略", "P-189", "KDJ", "MA10"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p139_ma10_slope_1d": 0.5, "change_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p189_kdj_ma10_buy"]
EXIT_SIGNALS = ["csg_p189_kdj_ma10_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
