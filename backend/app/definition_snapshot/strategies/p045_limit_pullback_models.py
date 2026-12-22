"""P045 只做涨停回调四模型（待实现策略转化）。"""
import polars as pl

META = {
    "id": "p045_limit_pullback_models",
    "name": "P045 只做涨停回调四模型",
    "description": "覆盖双阳震仓、三阴反转、绝处逢生、天地双剑四种涨停回调模型，任一模型成立时买入；跌破MA5离场。",
    "tags": ["待实现策略", "P-045", "涨停回调", "多模型"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"change_pct": 0.5, "vol_ratio_5d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p045_model1_double_yang_shake", "csg_p045_model2_three_yin_reversal", "csg_p045_model3_desperate_revival", "csg_p045_model4_heaven_earth_dual_sword"]
EXIT_SIGNALS = ["csg_p118_exit_below_ma5"]
STOP_LOSS = -0.05
MAX_HOLD_DAYS = 5


def filter(df, params):
    return pl.lit(True)
