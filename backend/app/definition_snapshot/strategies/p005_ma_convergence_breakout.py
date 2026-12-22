"""P-005 均线粘合与主力成本箱体（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p005_ma_convergence_breakout",
    "name": "P005 均线粘合箱体突破",
    "description": "5/10/20/30/60日均线持续粘合后，收盘放量突破前20日箱体上沿时买入；跌破MA20离场。",
    "tags": ["待实现策略", "P-005", "均线粘合", "箱体突破"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"vol_ratio_5d": 0.5, "change_pct": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p005_ma_convergence_breakout_buy"]
EXIT_SIGNALS = ["csg_p005_break_ma20_exit"]
STOP_LOSS = -0.06
MAX_HOLD_DAYS = 30


def filter(df, params):
    return pl.lit(True)
