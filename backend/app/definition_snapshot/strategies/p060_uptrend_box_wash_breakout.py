"""P-060-主力四种洗盘结构（待实现策略转化）。落地上升趋势窄幅缩量箱体洗盘后放量突破。"""
import polars as pl

META = {
    "id": "p060_uptrend_box_wash_breakout",
    "name": "P060 上升趋势箱体洗盘突破",
    "description": "MA20>MA60的上升趋势中，此前7日箱体振幅≤10%、近7日均量≤近20日均量80%的缩量洗盘，今日收阳涨≥4%、量≥5日均量1.5倍并突破箱体高点买入；跌破MA10离场。",
    "tags": ["待实现策略", "P060", "洗盘", "箱体突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p060_uptrend_box_wash_breakout_buy"]
EXIT_SIGNALS = ["csg_p072_break_ma10_exit"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 10


def filter(df, params):
    return pl.lit(True)
