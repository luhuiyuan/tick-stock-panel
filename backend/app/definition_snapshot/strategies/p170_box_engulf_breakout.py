"""前20日箱体振幅≤8%，前3日连续阴线，当日阳线实体吞没前3日阴线实体且收盘突破前20日箱体上沿、成交量≥20日均量1.5倍时买入；跌破MA20离场。"""
import polars as pl

META = {
    "id": "p170_box_engulf_breakout",
    "name": "P170 横盘箱体一阳吞三阴突破",
    "description": "前20日箱体振幅≤8%，前3日连续阴线，当日阳线实体吞没前3日阴线实体且收盘突破前20日箱体上沿、成交量≥20日均量1.5倍时买入；跌破MA20离场。",
    "tags": ['待实现策略', 'P170', '箱体突破', '一阳吞三阴', '放量'],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {'change_pct': 0.5, 'uf_p158_vol_ratio_20': 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p170_box_engulf_breakout_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 15


def filter(df, params):
    return pl.lit(True)
