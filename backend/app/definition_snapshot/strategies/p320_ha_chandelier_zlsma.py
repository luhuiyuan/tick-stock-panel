"""P-320-平均K线+吊灯止损+ZLSMA50策略（待实现策略转化，按A股日线做多）。"""
import polars as pl

META = {
    "id": "p320_ha_chandelier_zlsma",
    "name": "P320 平均K线吊灯止损ZLSMA50",
    "description": "收盘在ZLSMA50上方，且平均K线实体向上穿越吊灯多头止损线（最高价-2×ATR1）时买入；平均K线跌破吊灯止损线或收盘跌破ZLSMA50离场。",
    "tags": ["待实现策略", "P320", "HeikinAshi", "ChandelierExit", "ZLSMA"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "ha_body_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p320_ha_chandelier_buy"]
EXIT_SIGNALS = ["csg_p320_below_zlsma_exit", "csg_p320_ha_below_chandelier_exit"]
STOP_LOSS = -0.05
TRAILING_STOP = 0.15
MAX_HOLD_DAYS = 30


def filter(df, params):
    return pl.lit(True)
