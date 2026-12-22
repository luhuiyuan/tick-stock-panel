"""P-208-涨停首板放量阴破位洗盘（待实现策略转化）。规则完全由信号库 csg_* 列承载，本文件只负责组合与风控。"""
import polars as pl

META = {
    "id": "p208_first_board_yin_wash",
    "name": "P208 首板放量阴洗盘反包",
    "description": "首板后次日高开巨量阴线，洗盘期缩量至阴线量50%以下，随后放量阳线站上阴线收盘价时买入；收盘跌破MA10离场。",
    "tags": ["待实现策略", "P208", "洗盘反包"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p208_first_board_yin_wash_buy"]
EXIT_SIGNALS = ["csg_p236_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
