"""P-134-深度回调底部缩量吸筹与首板后横盘突围（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p134_bottom_first_board_box_breakout",
    "name": "P134 深跌底部首板后平台搓揉突围",
    "description": "此前120日较最高收盘回撤≥30%且处于60日低位区间，出现首板异动；首板后5日横盘振幅≤12%、平台低点不破首板前20日底部支撑，今日放量阳线突破平台箱体买入。",
    "tags": ["待实现策略", "P134", "底部首板", "平台突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p134_bottom_first_board_box_breakout_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
