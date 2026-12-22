"""P-217-北京炒家低位首板（待实现策略转化）。日线口径：低位首板涨停买入，次日了结。"""
import polars as pl

META = {
    "id": "p217_low_first_board",
    "name": "P217 低位首板隔日",
    "description": "60日价格位置≤0.4的低位出现首板涨停时买入，最长持有1个交易日了结，跌破MA5止损。",
    "tags": ["待实现策略", "P217", "首板", "低吸"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p217_low_first_board_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 1


def filter(df, params):
    return pl.lit(True)
