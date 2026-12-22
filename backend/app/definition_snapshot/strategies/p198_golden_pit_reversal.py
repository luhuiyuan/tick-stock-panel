"""P-198-高位缩量上涨与放量下跌三法则（待实现策略转化）。落地法则三：超跌末端放量长阴后黄金坑反包。"""
import polars as pl

META = {
    "id": "p198_golden_pit_reversal",
    "name": "P198 放量长阴黄金坑反包",
    "description": "4日前放量长阴（实体≥4%、量≥5日均量2倍），随后3日低位附近出现缩量长下影止跌K且不连续崩塌，今日放量大阳反包长阴开盘价买入，跌破MA5止损。",
    "tags": ["待实现策略", "P198", "黄金坑", "反包"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p198_golden_pit_reversal_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
