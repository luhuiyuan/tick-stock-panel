"""P-052-主力阳线陷阱与吃货辨别（待实现策略转化）。落地窄幅持续放量箱体的大阳启动。"""
import polars as pl

META = {
    "id": "p052_narrow_box_volume_breakout",
    "name": "P052 窄幅放量箱体大阳启动",
    "description": "近20日箱体振幅≤15%、近20日均量≥近60日均量1.3倍的持续放量窄幅箱体，今日收阳涨≥5%、量≥5日均量1.5倍并突破前20日箱体高点买入；跌破MA10离场。",
    "tags": ["待实现策略", "P052", "箱体", "放量启动"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p052_narrow_box_volume_big_yang_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
