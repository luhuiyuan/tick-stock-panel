"""P-232-底部三特征（待实现策略转化）。低位吸筹阳线+双针探底+倍量涨停启动。"""
import polars as pl

META = {
    "id": "p232_bottom_three_features",
    "name": "P232 底部三特征启动",
    "description": "60日低位近10日至少6根阳线、近5日至少2根长下影探底K且收盘贴近MA5/MA10，当日倍量涨停启动买入，跌破MA5止损。",
    "tags": ["待实现策略", "P232", "底部", "涨停"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p232_bottom_three_features_limit_up_buy"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
