"""P-046-主升浪前四个信号（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p046_four_signals_breakout",
    "name": "P046 主升浪前四信号放量突破",
    "description": "近20日出现低位倍量涨停（涨停且量≥前5日均量2倍），今日向上跳空（最低>昨日最高）、近5日至少4根阳线、前3日成交量逐日递增且今日量为昨日2倍、收阳并越过该涨停K高点买入；跌破MA10离场。",
    "tags": ["待实现策略", "P046", "主升浪", "跳空", "倍量"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p046_four_signals_breakout_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
