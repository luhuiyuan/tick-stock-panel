"""P-185-五步搭建趋势回调交易系统（待实现策略转化）。日线版：多头结构突破前高后回踩支撑，锤子线+实体阳线确认。"""
import polars as pl

META = {
    "id": "p185_trend_pullback_system",
    "name": "P185 五步趋势回调",
    "description": "近10日高低点均高于前10日，4日前收盘突破前20日箱体上沿，回踩该支撑不破且先出反转锤子线、次日实体阳线确认买入，收盘跌破MA20离场。",
    "tags": ["待实现策略", "P185", "趋势回调", "支撑阻力互换"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p185_trend_pullback_hammer_confirm_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
