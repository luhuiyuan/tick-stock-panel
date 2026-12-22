"""P-300-网格×海龟状态切换融合策略（待实现策略转化，落地ER趋势态海龟突破腿）。"""
import polars as pl

META = {
    "id": "p300_er_state_turtle",
    "name": "P300 ER趋势态海龟突破",
    "description": "20日效率比ER≥0.5判定趋势态、30日动量为正且收盘突破前20日高点并站上MA20时买入；收盘跌破MA20离场。网格分支与LightGBM状态预测未在单标的策略中编码。",
    "tags": ["待实现策略", "P300", "效率比", "海龟", "状态切换"],
    "asset_types": ["stock"],
    "timeframes": ["1d"],
    "params": [],
    "scoring": {"uf_p300_er20": 0.5, "momentum_30d": 0.5},
    "order_by": "score",
    "descending": True,
    "limit": 100,
}
EXECUTION_BACKEND = "polars_expr"
ENTRY_SIGNALS = ["csg_p300_er_trend_turtle_buy"]
EXIT_SIGNALS = ["csg_p318_below_ma20_exit"]
STOP_LOSS = -0.08
MAX_HOLD_DAYS = 20


def filter(df, params):
    return pl.lit(True)
