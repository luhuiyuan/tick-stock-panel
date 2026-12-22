"""P-088-ICT公允价值缺口模型（待实现策略转化，日线代理）。"""
import polars as pl

META = {
    "id": "p088_ict_fvg_sweep",
    "name": "P088 ICT FVG清扫回收",
    "description": "近15日形成看涨FVG（当日最低>2日前最高），今日回踩FVG区间并盘中跌破前10日低点后收盘收回，收阳涨≥4%、量≥5日均量1.5倍且收盘不破FVG下沿买入；跌破MA20离场。",
    "tags": ["待实现策略", "P088", "ICT", "FVG", "流动性清扫"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p088_fvg_liquidity_sweep_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
